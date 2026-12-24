/**
 * helpContent.test.ts — glossaryDef's live-threshold templating: a static
 * entry passes through unchanged, a threshold-bearing entry interpolates the
 * given live values, and the same entry degrades every number to "—" (never a
 * guessed value) when thresholds are unavailable.
 */
import { describe, expect, it } from "vitest";
import { GLOSSARY, TAB_HELP, glossaryDef } from "./helpContent";
import type { Thresholds } from "../api/types";

const LIVE: Thresholds = {
  pbo_max: 0.5,
  dsr_min: 0.95,
  net_sharpe_min: 0.5,
  max_drawdown_max: 0.3,
  stress_max_drawdown: 0.5,
  kelly_fraction: 0.5,
  kelly_cap: 0.2,
  robinhood_max_notional_per_order: 2500,
  agentic_max_candidates: 25,
  discovery_auto_watch_max_active: 123,
  discovery_auto_watch_sell_days: 7,
  retrain_window_days: 30,
  forecast_gate_min_improvement: 0.005,
  forecast_gate_min_obs: 60,
};

describe("glossaryDef", () => {
  it("returns undefined for an unknown key", () => {
    expect(glossaryDef("not-a-real-term")).toBeUndefined();
  });

  it("passes a static entry through unchanged, ignoring thresholds", () => {
    expect(glossaryDef("conviction")).toBe(GLOSSARY["conviction"]);
    expect(glossaryDef("conviction", LIVE)).toBe(GLOSSARY["conviction"]);
  });

  it("interpolates live threshold values into a function entry", () => {
    const def = glossaryDef("deployable", LIVE)!;
    expect(def).toContain("PBO < 0.5");
    expect(def).toContain("DSR > 0.95");
    expect(def).toContain("net-of-cost Sharpe > 0.5");
    expect(def).toContain("Max Drawdown < 30%");
  });

  it("degrades every number to '—' when thresholds are null (not a guess)", () => {
    const def = glossaryDef("deployable", null)!;
    expect(def).toContain("PBO < —");
    expect(def).toContain("DSR > —");
    expect(def).toContain("Max Drawdown < —");
    expect(def).not.toMatch(/\d/); // no digit anywhere — nothing fabricated
  });

  it("defaults to null thresholds when none are passed", () => {
    expect(glossaryDef("pbo")).toBe(glossaryDef("pbo", null));
  });

  it("renders distinct live values for pbo, dsr, sharpe ratio, max drawdown, kelly target", () => {
    expect(glossaryDef("pbo", LIVE)).toContain("< 0.5");
    expect(glossaryDef("dsr", LIVE)).toContain("> 0.95");
    expect(glossaryDef("sharpe ratio", LIVE)).toContain("> 0.5");
    expect(glossaryDef("max drawdown", LIVE)).toContain("30%");
    expect(glossaryDef("max drawdown", LIVE)).toContain("50%"); // stress gate
    expect(glossaryDef("kelly target", LIVE)).toContain("20%");
  });

  it("renders the live per-order notional cap when configured", () => {
    expect(glossaryDef("notional cap", LIVE)).toContain("$2,500.00");
  });

  it("renders 'not configured' rather than a fabricated $0.00 when the notional cap is unset", () => {
    const unset: Thresholds = { ...LIVE, robinhood_max_notional_per_order: 0 };
    const def = glossaryDef("notional cap", unset)!;
    expect(def).toContain("not configured");
    expect(def).not.toContain("$0.00");
  });

  it("degrades the notional cap to 'not configured' when thresholds are null (not a guessed $0.00)", () => {
    const def = glossaryDef("notional cap", null)!;
    expect(def).toContain("not configured");
    expect(def).not.toContain("$0.00");
  });

  it("renders live values for opportunity scan", () => {
    expect(glossaryDef("opportunity scan", LIVE)).toContain("25 candidates");
  });

  it("renders live values for discovery auto-watch", () => {
    const text = glossaryDef("discovery auto-watch", LIVE);
    expect(text).toContain("after 7 NYSE trading day(s)");
    expect(text).toContain("limit of 123 active names");
  });

  it("degrades discovery auto-watch to '—' when thresholds are null", () => {
    expect(glossaryDef("discovery auto-watch", null)).toContain("limit of — active names");
  });

  it("degrades opportunity scan to '—' when thresholds are null", () => {
    expect(glossaryDef("opportunity scan", null)).toContain("— candidates");
  });

  it("renders the naive gate's live settings from /thresholds (forecasting rebuild F6b)", () => {
    const def = glossaryDef("naive gate", { ...LIVE, forecast_gate_min_improvement: 0.01, forecast_gate_min_obs: 40 });
    expect(def).toContain("1.0%");
    expect(def).toContain("40 non-overlapping outcomes");
    expect(def).not.toContain("no skill would look");
    expect(glossaryDef("naive gate", { ...LIVE, forecast_gate_max_p: 0.05 })).toContain("at most 5% of the time");
    expect(glossaryDef("naive gate", { ...LIVE, forecast_gate_max_p: 1 })).not.toContain("of the time");
  });

  it("degrades the naive gate numbers to '—' when thresholds are null (not a guess)", () => {
    const def = glossaryDef("naive gate", null) ?? "";
    expect(def).toContain("at least — lower than");
    expect(def).toContain("at least — non-overlapping outcomes");
    expect(def).not.toMatch(/0\.5%|\b60\b/);
  });

  it("no longer carries a 'follow minimum' glossary entry (Follow-a-Pilot was removed)", () => {
    expect(glossaryDef("follow minimum", LIVE)).toBeUndefined();
  });
});

describe("TAB_HELP content integrity", () => {
  it("every keyConcept resolves to a real GLOSSARY entry", () => {
    for (const [tabKey, help] of Object.entries(TAB_HELP)) {
      for (const key of help.keyConcepts) {
        expect(GLOSSARY, `${tabKey} references unknown glossary key "${key}"`).toHaveProperty(key);
      }
    }
  });
});

describe("Data auto-refresh glossary entries", () => {
  // These describe user-set localStorage preferences (the refresh interval,
  // per-category floors/defaults), not a GET /thresholds-sourced value, so
  // quoting a current number here would describe something that can drift
  // with no update mechanism to catch it -- see helpContent.ts's comment
  // just above these three entries.
  it("contain zero numeric literals", () => {
    for (const key of ["auto-refresh", "safety telemetry", "market session"]) {
      const entry = GLOSSARY[key];
      expect(entry, `missing GLOSSARY entry "${key}"`).toBeDefined();
      expect(typeof entry).toBe("string");
      expect(entry as string).not.toMatch(/\d/);
    }
  });
});

describe("Extended-hours paper help (live thresholds, never literals)", () => {
  const T = {
    ...LIVE,
    paper_ext_max_spread_bps: 35,
    paper_ext_limit_buffer_bps: 12,
    paper_ext_exit_limit_buffer_bps: 25,
    paper_ext_max_quote_age_seconds: 90,
    fmp_paper_starting_cash: 1_000_000,
    forward_test_sleeve_cash: 50_000,
    module_sleeve_cash: 40_000,
    rule_arm_sleeve_cash: 30_000,
  };
  it("extended-hours fills quote the live spread, buffer and quote age", () => {
    const def = glossaryDef("extended-hours fills", T) ?? "";
    expect(def).toContain("35.0 bps");
    expect(def).toContain("12.0 bps");
    expect(def).toContain("90 seconds");
    expect(def).toContain("separate limit buffer of 25.0 bps");
    expect(def).toContain("Kelly");
  });
  it("degrades to '—' when thresholds are null", () => {
    const def = glossaryDef("extended-hours fills", null) ?? "";
    expect(def).toContain("— bps");
    expect(def).toContain("— seconds");
    expect(def).toContain("separate limit buffer of — bps");
    expect(def).not.toMatch(/\b(35|12|90|25)\b/);
  });
  it("the paper-broker tab help says which trade-quality caps ship off, not 'all on by default'", () => {
    const d = TAB_HELP["paper-broker"].description;
    expect(d).not.toContain("all on by default");
    expect(d).toContain("2026-11-25");
    expect(d).toMatch(/entry cap, the sector cap and the run-up filter ship off/);
    expect(d).toMatch(/earnings blackout and the re-entry cooldown after a stop ship off too/);
    expect(d).toMatch(/the ATR stop and the calibrated regime stay on/);
  });
  it("paper account size reads starting cash and sleeve budgets from thresholds", () => {
    const def = glossaryDef("paper account size", T) ?? "";
    expect(def).toContain("$1,000,000.00");
    expect(def).toContain("$50,000.00");
    expect(def).toContain("$40,000.00");
    expect(def).toContain("$30,000.00");
    expect(glossaryDef("paper account size", null)).not.toMatch(/\$/);
  });
  it("paper sessions and the S3 re-base are static prose with no S3 cutoff time", () => {
    expect(glossaryDef("paper sessions")).toContain("regular-hours only");
    expect(glossaryDef("s3 re-base")).toContain("Voided (pre-re-base arm)");
    expect(TAB_HELP["rule-tests"]).toBeDefined();
  });
});
