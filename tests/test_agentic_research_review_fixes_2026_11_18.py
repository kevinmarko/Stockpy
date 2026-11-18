"""Review fixes (2026-11-18) for execution/agentic_research.py.

1. Cite provenance: in a CYCLE run (the run folder holds ``cycle.json``) a
   ``file:`` cite must point at a file ``agentic_inputs.assemble`` wrote from
   captured MCP responses and that is unchanged since (``verify_assembled``);
   a hand-written file is a thesis error. An ATTENDED run keeps allowing hand
   saved files but lists them in ``unverified_cite_files``. The manifest
   (``inputs/.assembled.json``) is never a cite source.
2. The research stage verdict in code: ``research_required_ok`` plus
   ``research_doc_errors`` / ``research_errors_by_symbol`` / ``required_symbols``.

Fully offline; every file lives under ``tmp_path``.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from execution import agentic_inputs as ai
from execution import agentic_research as ar

GEN = "2026-11-03T15:00:00+00:00"
RUN_ID = "20261103T150000Z"
TODAY = date(2026, 11, 3)
REGIME = {"data": {"market_regime": "RISK ON", "hmm_risk_on_probability": 0.72}}

# True when the parallel change adding the assemble manifest has landed; the
# provenance tests then build real manifests with ``assemble``. Until then
# they stub ``verify_assembled`` (see ``_stub_verifier``).
HAS_VERIFIER = hasattr(ai, "verify_assembled")


@pytest.fixture(autouse=True)
def _frozen_today(monkeypatch):
    monkeypatch.setattr(ar, "_today_et", lambda: TODAY)


def queue():
    return {"mode": "live", "generated_at": GEN, "kill_switch_active": False, "intents": [
        {"client_order_id": "c-T", "symbol": "T", "side": "buy", "conviction": 0.95,
         "target_notional": 150.0, "allow_place": True, "gate_allowed": True, "qty": None},
        {"client_order_id": "c-F", "symbol": "F", "side": "sell", "conviction": 0.8,
         "target_notional": 120.0, "allow_place": True, "gate_allowed": True, "qty": 10.0},
    ]}


def good_entry():
    return {"next_earnings": {"date": "2026-11-20", "source": "get_earnings_calendar"},
            "analyst_ratings": {"buy": 12, "hold": 5, "sell": 1, "source": "get_equity_analyst_ratings"},
            "recent_filings": [], "data_gaps": []}


def research(**symbols):
    syms = symbols or {"T": good_entry(), "F": good_entry()}
    return {"queue_generated_at": GEN, "symbols": syms}


def thesis_citing(cite_file="regime.json"):
    return {"symbol": "T", "side": "buy", "thesis": "Risk-on regime backs the buy.",
            "invalidation": "Regime flips to risk-off.", "horizon": "30d",
            "drivers": [
                {"name": "conviction", "value": 0.95, "cite": "queue:intents[client_order_id=c-T].conviction"},
                {"name": "hmm", "value": 0.72, "cite": f"file:{cite_file}:data.hmm_risk_on_probability"},
            ], "flags": [], "data_gaps": []}


def theses(**items):
    return {"queue_generated_at": GEN, "theses": items}


def _run(tmp_path, *, cycle: bool, research_doc=None, theses_doc=None):
    run = ar.run_dir_for_queue(queue(), output_dir=tmp_path)
    assert run.name == RUN_ID
    (run / "inputs").mkdir(parents=True, exist_ok=True)
    if cycle:
        (run / "cycle.json").write_text(json.dumps({"run_id": RUN_ID, "status": "running"}))
    (run / ar.RESEARCH_FILENAME).write_text(json.dumps(research_doc or research()))
    (run / ar.THESES_FILENAME).write_text(json.dumps(theses_doc or theses(**{"c-T": thesis_citing()})))
    (tmp_path / "execution_queue.json").write_text(json.dumps(queue()))
    return run


def _hand_write(run, name="regime.json", data=REGIME):
    (run / "inputs" / name).write_text(json.dumps(data))


def _assemble(tmp_path, run, name="regime.json", data=REGIME):
    """Write ``inputs/<name>`` through the real capture → assemble path."""
    raw = run / "inputs" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    seq = len(list(raw.glob("*.json"))) + 1
    (raw / f"{seq:04d}_get_regime_status.json").write_text(json.dumps({
        "tool_name": "mcp__investyo__get_regime_status", "tool_input": {"n": name},
        "tool_response": json.dumps(data), "captured_at": "2026-11-03T15:01:00+00:00",
        "session_id": "s1"}))
    res = ai.assemble(RUN_ID, "get_regime_status", name, where=[f"n={name}"], output_dir=tmp_path)
    assert "written" in res, res
    assert json.loads((run / "inputs" / name).read_text()) == data


def _stub_verifier(monkeypatch, verified=()):
    """Stand-in for ``agentic_inputs.verify_assembled`` until it exists."""
    def verify(run_dir, name):
        return None if name in verified else "not in the assemble manifest"
    monkeypatch.setattr(ai, "verify_assembled", verify, raising=False)


# ---------------------------------------------------------------------------
# 1. Cite provenance
# ---------------------------------------------------------------------------

class TestCiteProvenance:
    def test_cycle_run_hand_written_cite_is_rejected(self, tmp_path, monkeypatch):
        if not HAS_VERIFIER:
            _stub_verifier(monkeypatch)
        run = _run(tmp_path, cycle=True)
        _hand_write(run)
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["is_cycle_run"] is True
        errs = art["thesis_errors"]["c-T"]
        assert any(e.startswith("driver 'hmm': inputs/regime.json is not a captured tool response (")
                   for e in errs), errs
        assert art["valid_thesis_ids"] == []
        assert "c-T" in art["missing_thesis_ids"]          # → push says "thesis unavailable"
        assert art["unverified_cite_files"] == ["regime.json"]

    def test_cycle_run_assembled_cite_is_accepted(self, tmp_path, monkeypatch):
        run = _run(tmp_path, cycle=True)
        if HAS_VERIFIER:
            _assemble(tmp_path, run)
        else:
            _stub_verifier(monkeypatch, verified={"regime.json"})
            _hand_write(run)
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["thesis_errors"] == {}, art["thesis_errors"]
        assert art["valid_thesis_ids"] == ["c-T"]
        assert art["unverified_cite_files"] == []

    def test_cycle_run_file_modified_after_assemble_is_rejected(self, tmp_path, monkeypatch):
        run = _run(tmp_path, cycle=True)
        tampered = {"data": {"market_regime": "RISK ON", "hmm_risk_on_probability": 0.72, "x": 1}}
        if HAS_VERIFIER:
            _assemble(tmp_path, run)
        else:
            # Stub: verified only while the content is what "assemble" wrote.
            def verify(run_dir, name):
                body = json.loads((run_dir / "inputs" / name).read_text())
                return None if body == REGIME else "changed since assemble"
            monkeypatch.setattr(ai, "verify_assembled", verify, raising=False)
            _hand_write(run)
        assert ar.load_run_artifacts(queue(), tmp_path, preflight=None)["valid_thesis_ids"] == ["c-T"]
        _hand_write(run, data=tampered)       # the cited value is unchanged, the file is not
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert any("inputs/regime.json is not a captured tool response" in e
                   for e in art["thesis_errors"]["c-T"])
        assert art["valid_thesis_ids"] == []

    def test_attended_run_allows_hand_saved_file_but_lists_it(self, tmp_path, monkeypatch):
        if not HAS_VERIFIER:
            _stub_verifier(monkeypatch)
        run = _run(tmp_path, cycle=False)
        _hand_write(run)
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["is_cycle_run"] is False
        assert art["thesis_errors"] == {} and art["valid_thesis_ids"] == ["c-T"]
        assert art["unverified_cite_files"] == ["regime.json"]

    def test_attended_cli_reports_unverified_files_and_keeps_exit_code(self, tmp_path, monkeypatch, capsys):
        if not HAS_VERIFIER:
            _stub_verifier(monkeypatch)
        run = _run(tmp_path, cycle=False)
        _hand_write(run)
        assert ar.main(["validate", "--output-dir", str(tmp_path)]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True and out["unverified_cite_files"] == ["regime.json"]
        assert out["is_cycle_run"] is False

    def test_cycle_cli_rejects_hand_written_cite(self, tmp_path, monkeypatch, capsys):
        if not HAS_VERIFIER:
            _stub_verifier(monkeypatch)
        run = _run(tmp_path, cycle=True)
        _hand_write(run)
        assert ar.main(["validate", "--output-dir", str(tmp_path)]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and "c-T" in out["thesis_errors"]
        assert out["missing_thesis_ids"] == ["c-F", "c-T"]

    def test_manifest_dotfile_is_never_a_cite_source(self, tmp_path, monkeypatch):
        if not HAS_VERIFIER:
            _stub_verifier(monkeypatch)
        run = _run(tmp_path, cycle=False, theses_doc=theses(**{"c-T": thesis_citing(".assembled.json")}))
        (run / "inputs" / ".assembled.json").write_text(json.dumps(REGIME))
        sources, errors = ar.load_cite_sources(run)
        assert ".assembled.json" not in sources and errors == []
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert any("inputs/.assembled.json was not saved" in e for e in art["thesis_errors"]["c-T"])
        assert ".assembled.json" not in art["unverified_cite_files"]

    def test_real_manifest_is_not_listed_as_a_source(self, tmp_path):
        if not HAS_VERIFIER:
            pytest.skip("agentic_inputs.verify_assembled / the manifest has not landed yet")
        run = _run(tmp_path, cycle=True)
        _assemble(tmp_path, run)
        assert (run / "inputs" / ".assembled.json").is_file()
        sources, _ = ar.load_cite_sources(run)
        assert sorted(sources) == ["regime.json"]

    def test_cycle_run_fails_closed_without_the_verifier(self, tmp_path, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def no_verifier(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "execution.agentic_inputs" and fromlist and "verify_assembled" in fromlist:
                raise ImportError("verify_assembled not available")
            return real_import(name, globals, locals, fromlist, level)

        monkeypatch.setattr(builtins, "__import__", no_verifier)
        run = _run(tmp_path, cycle=True)
        _hand_write(run)
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["valid_thesis_ids"] == []
        assert any("verifier unavailable" in e for e in art["thesis_errors"]["c-T"])

    def test_crashing_verifier_counts_as_unverified(self, tmp_path, monkeypatch):
        def boom(run_dir, name):
            raise RuntimeError("manifest corrupt")
        monkeypatch.setattr(ai, "verify_assembled", boom, raising=False)
        run = _run(tmp_path, cycle=True)
        _hand_write(run)
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["unverified_cite_files"] == ["regime.json"]
        assert art["valid_thesis_ids"] == []

    def test_queue_cites_are_unaffected_in_a_cycle_run(self, tmp_path, monkeypatch):
        if not HAS_VERIFIER:
            _stub_verifier(monkeypatch)
        t = thesis_citing()
        t["drivers"] = t["drivers"][:1]                    # queue: cite only
        _run(tmp_path, cycle=True, theses_doc=theses(**{"c-T": t}))
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["thesis_errors"] == {} and art["valid_thesis_ids"] == ["c-T"]


# ---------------------------------------------------------------------------
# 2. Research stage verdict
# ---------------------------------------------------------------------------

def _pf(*passed):
    return {"queue_generated_at": GEN, "verdicts": [
        {"client_order_id": c, "passed": c in passed} for c in ("c-T", "c-F")]}


class TestResearchRequiredOk:
    def test_clean(self, tmp_path):
        _run(tmp_path, cycle=False)
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is True
        assert art["required_symbols"] == ["F", "T"]
        assert art["research_doc_errors"] == [] and art["research_errors_by_symbol"] == {}

    def test_extra_non_required_symbol_with_errors_is_still_ok(self, tmp_path):
        bad = good_entry()
        bad["next_earnings"]["date"] = "2026-10-01"       # in the past
        _run(tmp_path, cycle=False, research_doc=research(T=good_entry(), F=bad))
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=_pf("c-T"))
        assert art["required_symbols"] == ["T"]
        assert art["research_required_ok"] is True
        assert list(art["research_errors_by_symbol"]) == ["F"]
        assert art["research_errors"]                       # the flat list still has F's error

    def test_extra_symbol_not_in_queue_with_errors_is_still_ok(self, tmp_path):
        _run(tmp_path, cycle=False,
             research_doc=research(T=good_entry(), F=good_entry(), XYZ={"next_earnings": None}))
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is True
        assert "XYZ" in art["research_errors_by_symbol"]

    def test_required_symbol_missing_fails(self, tmp_path):
        _run(tmp_path, cycle=False, research_doc=research(T=good_entry()))
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is False
        assert art["research_doc_errors"] == ["research: no entry for queue symbol(s) F"]
        assert art["research_errors_by_symbol"] == {}

    def test_required_symbol_with_errors_fails(self, tmp_path):
        bad = good_entry()
        bad["analyst_ratings"] = None                       # no data_gaps entry
        _run(tmp_path, cycle=False, research_doc=research(T=bad, F=good_entry()))
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is False
        assert art["research_doc_errors"] == []
        assert list(art["research_errors_by_symbol"]) == ["T"]
        assert any("analyst_ratings" in e for e in art["research_errors_by_symbol"]["T"])

    def test_lower_case_key_for_required_symbol_fails(self, tmp_path):
        _run(tmp_path, cycle=False, research_doc=research(t=good_entry(), F=good_entry()))
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is False
        assert "t" in art["research_errors_by_symbol"]

    def test_wrong_queue_fails(self, tmp_path):
        doc = research()
        doc["queue_generated_at"] = "2026-11-02T15:00:00+00:00"
        _run(tmp_path, cycle=False, research_doc=doc)
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is False
        assert len(art["research_doc_errors"]) == 1 and "is not this queue" in art["research_doc_errors"][0]

    def test_missing_file_fails(self, tmp_path):
        run = _run(tmp_path, cycle=False)
        (run / ar.RESEARCH_FILENAME).unlink()
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is False
        assert art["research_doc_errors"] == ["research.json not found"]

    def test_no_symbols_object_fails(self, tmp_path):
        _run(tmp_path, cycle=False, research_doc={"queue_generated_at": GEN, "symbols": []})
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=None)
        assert art["research_required_ok"] is False
        assert art["research_doc_errors"] == ["research: 'symbols' must be an object keyed by symbol"]

    def test_nothing_passed_means_nothing_required(self, tmp_path):
        _run(tmp_path, cycle=False, research_doc=research(X=good_entry()))
        art = ar.load_run_artifacts(queue(), tmp_path, preflight=_pf())
        assert art["required_symbols"] == [] and art["research_required_ok"] is True

    def test_flat_research_errors_unchanged(self):
        """``validate_research`` is still the flat list, coverage line last."""
        bad = good_entry()
        bad["analyst_ratings"] = None
        doc = research(T=bad)
        doc["queue_generated_at"] = "x"
        errs = ar.validate_research(doc, queue(), today=TODAY)
        assert "is not this queue" in errs[0]
        assert "analyst_ratings" in errs[1]
        assert errs[-1] == "research: no entry for queue symbol(s) F"

    def test_cli_carries_the_verdict(self, tmp_path, capsys):
        _run(tmp_path, cycle=False, research_doc=research(T=good_entry()))
        assert ar.main(["validate", "--output-dir", str(tmp_path)]) == 1
        out = json.loads(capsys.readouterr().out)
        for key in ("research_doc_errors", "research_errors_by_symbol", "required_symbols",
                    "research_required_ok", "unverified_cite_files", "research_errors"):
            assert key in out
        assert out["research_required_ok"] is False and out["required_symbols"] == ["F", "T"]
