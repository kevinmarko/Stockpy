"""Edge-case tests for .claude/skills/stockpy-gate-audit/scripts/classify_gate.py (stdlib gate classifier).

All inputs are synthetic records built in memory or written into tmp paths; no tool, network or DB is
touched. They pin the behaviours a deployability gate must never get wrong: strict thresholds,
fail-closed on missing values, and never trusting the platform's own flag blindly.
"""
from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path

_SCRIPT = (Path(__file__).resolve().parent.parent
           / ".claude" / "skills" / "stockpy-gate-audit" / "scripts" / "classify_gate.py")
_spec = importlib.util.spec_from_file_location("classify_gate_under_test", _SCRIPT)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
classify, load_records = _mod.classify, _mod.load_records


def rec(sharpe=0.7, dsr=0.99, pbo=0.1, mdd=0.15, dep=True, basis="cpcv", vid="x", holdings=0):
    return {
        "id": "p", "name": "P", "validation_strategy_id": vid, "holdings_count": holdings,
        "headline": {"sharpe": sharpe, "dsr": dsr, "pbo": pbo, "max_drawdown": mdd,
                     "deployable": dep, "pbo_basis": basis},
    }


class Thresholds(unittest.TestCase):
    def test_clean_pass(self):
        self.assertEqual(classify(rec())["state"], "PASS")

    def test_thresholds_are_strict(self):
        # The gate is Sharpe > 0.50, DSR > 0.95, PBO < 0.50, MaxDD < 0.30 -- equality fails.
        for kw, metric in [({"sharpe": 0.50}, "sharpe"), ({"dsr": 0.95}, "dsr"),
                           ({"pbo": 0.50}, "pbo"), ({"mdd": 0.30}, "max_drawdown")]:
            out = classify(rec(dep=False, **kw))
            self.assertEqual(out["state"], "FAIL", kw)
            self.assertIn(metric, out["failing"])

    def test_just_inside_is_pass_with_thin_margin_flag(self):
        out = classify(rec(sharpe=0.5001, dep=True))
        self.assertEqual(out["state"], "PASS")
        self.assertIn("THIN_MARGIN_SHARPE", out["flags"])


class FailClosed(unittest.TestCase):
    def test_missing_metric_is_incomplete_never_pass(self):
        for bad in (None, float("nan"), float("inf"), "0.7", True):
            out = classify(rec(pbo=bad, dep=True))
            self.assertEqual(out["state"], "INCOMPLETE", repr(bad))
            self.assertIn("pbo", out["unmeasured"])

    def test_failing_beats_incomplete(self):
        self.assertEqual(classify(rec(sharpe=0.1, pbo=None, dep=False))["state"], "FAIL")

    def test_no_registry_id_is_never_gated(self):
        r = rec(vid=None, holdings=20)
        r["headline"] = {k: None for k in r["headline"]}
        out = classify(r)
        self.assertEqual(out["state"], "NEVER_GATED")
        self.assertIn("HOLDINGS_WITHOUT_GATE", out["flags"])
        self.assertIsNone(out["recomputed_deployable"])

    def test_registry_id_but_all_null_headline_is_never_gated(self):
        r = rec()
        r["headline"] = {k: None for k in r["headline"]}
        self.assertEqual(classify(r)["state"], "NEVER_GATED")


class PlatformDisagreement(unittest.TestCase):
    def test_platform_says_deployable_but_numbers_fail(self):
        out = classify(rec(sharpe=0.3, dep=True))
        self.assertIn("PLATFORM_DEPLOYABLE_BUT_HEADLINE_FAILS", out["flags"])

    def test_platform_blocks_what_headline_passes(self):
        # Stress gate / universe-coverage gate are not in the headline, so this is plausible.
        out = classify(rec(dep=False))
        self.assertEqual(out["state"], "PASS")
        self.assertIn("PLATFORM_BLOCKED_BY_EXTRA_GATE", out["flags"])

    def test_missing_platform_verdict_is_flagged(self):
        self.assertIn("PLATFORM_VERDICT_MISSING", classify(rec(dep=None))["flags"])


class Labels(unittest.TestCase):
    def test_single_trial_pbo_is_labelled_not_trusted(self):
        out = classify(rec(pbo=0.0, basis="single_trial"))
        self.assertEqual(out["state"], "PASS")  # the platform gate passes it by convention...
        self.assertIn("PBO_SINGLE_TRIAL", out["flags"])  # ...but the report must say what it is

    def test_dsr_exactly_one_with_single_trial_is_suspect(self):
        out = classify(rec(dsr=1.0, basis="single_trial", pbo=0.0))
        self.assertIn("DSR_EXACTLY_1_SINGLE_TRIAL", out["flags"])
        self.assertNotIn("DSR_EXACTLY_1_SINGLE_TRIAL", classify(rec(dsr=1.0, basis="cpcv"))["flags"])

    def test_holdings_without_pass(self):
        self.assertIn("HOLDINGS_WITHOUT_PASS", classify(rec(sharpe=0.1, dep=False, holdings=5))["flags"])
        self.assertNotIn("HOLDINGS_WITHOUT_PASS", classify(rec(holdings=5))["flags"])


class Parsing(unittest.TestCase):
    def test_all_input_shapes(self):
        arr = [rec()]
        md = "# t\n\n```json\n" + json.dumps(arr) + "\n```"
        for text in (json.dumps(arr), json.dumps({"result": md}), md):
            self.assertEqual(len(load_records(text)), 1)

    def test_garbage_raises(self):
        with self.assertRaises(ValueError):
            load_records("no json here")


class Crosscheck(unittest.TestCase):
    """The JSON block is often pasted by hand; the rounded table in the same output is the witness."""

    def table(self, recs):
        rows = ["| ID | Name | Category | Deployable | Sharpe | DSR | PBO | Holdings |", "|--|--|--|--|--|--|--|--|"]
        for r in recs:
            h = r["headline"]
            rows.append(f"| `{r['id']}` | N | C | ✅ | {h['sharpe']:.2f} | {h['dsr']:.2f} | 0.00 | {r['holdings_count']} |")
        return "\n".join(rows)

    def recs(self):
        a, b = rec(sharpe=0.7123, dsr=0.9912, holdings=20), rec(sharpe=0.6, dsr=0.97, holdings=0)
        a["id"], b["id"] = "a", "b"
        return [a, b]

    def test_clean_paste_has_no_warnings(self):
        rs = self.recs()
        crosscheck = _mod.crosscheck
        self.assertEqual(crosscheck(self.table(rs), rs), [])

    def test_dropped_record_is_reported(self):
        rs = self.recs()
        crosscheck = _mod.crosscheck
        warns = crosscheck(self.table(rs), rs[:1])
        self.assertTrue(any("b" in w and "missing from the JSON" in w for w in warns))

    def test_mistyped_number_is_reported(self):
        rs = self.recs()
        text = self.table(rs)
        rs[0]["headline"]["sharpe"] = 0.8123
        crosscheck = _mod.crosscheck
        self.assertTrue(any("Sharpe" in w for w in crosscheck(text, rs)))

    def test_no_table_means_nothing_to_check(self):
        crosscheck = _mod.crosscheck
        self.assertEqual(crosscheck("just json", self.recs()), [])


if __name__ == "__main__":
    unittest.main()
