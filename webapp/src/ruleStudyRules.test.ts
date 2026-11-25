import { describe, expect, it } from "vitest";
import { entryRulesSummary, entryStudyRuleFor, fmtRuleValue } from "./ruleStudyRules";
import { MOCK_RULE_STUDIES } from "./api/mock";
import type { RuleStudyEntryRuleCheck } from "./api/types";

const NO_CAPS = { max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: null, regime_size_floor: 0.25, regime_veto: false };

describe("entryRulesSummary", () => {
  it("a control with every cap off reads 'no entry caps'", () => {
    expect(entryRulesSummary(NO_CAPS)).toBe("no entry caps · regime floor 0.25 · no regime veto");
  });

  it("names the caps that are on and the ones that are off", () => {
    expect(entryRulesSummary({ ...NO_CAPS, max_positions_per_sector: 2 })).toBe(
      "sector cap 2 · daily, run-up and earnings blackout rules off · regime floor 0.25 · no regime veto",
    );
    expect(entryRulesSummary({ ...NO_CAPS, max_positions_per_sector: 2, max_runup_20d: 0.1, regime_veto: true })).toBe(
      "sector cap 2 · run-up cap 0.1 · daily and earnings blackout rules off · regime floor 0.25 · regime veto on",
    );
  });

  it("arm H's earnings blackout is named when on (S3 amendment 8)", () => {
    expect(entryRulesSummary({ ...NO_CAPS, earnings_blackout_days: 5 })).toBe(
      "earnings blackout 5d · daily, sector and run-up rules off · regime floor 0.25 · no regime veto",
    );
    expect(entryRulesSummary({ ...NO_CAPS, earnings_blackout_days: null })).toBe(
      "no entry caps · regime floor 0.25 · no regime veto",
    );
  });

  it("missing rules or floor are unavailable, never invented", () => {
    expect(entryRulesSummary(null)).toBe("rules unavailable");
    expect(entryRulesSummary({ ...NO_CAPS, regime_size_floor: null })).toContain("regime floor unavailable");
  });
});

describe("fmtRuleValue", () => {
  const row = (over: Partial<RuleStudyEntryRuleCheck>): RuleStudyEntryRuleCheck => ({
    rule: "max_positions_per_sector", label: "Sector cap", setting: "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    live: null, live_readable: true, control: null, matches: true, ...over,
  });

  it("a null cap is off; an unreadable live value is unavailable, not off", () => {
    expect(fmtRuleValue(row({}), "live")).toBe("off");
    expect(fmtRuleValue(row({ live: 2 }), "live")).toBe("2");
    expect(fmtRuleValue(row({ live_readable: false }), "live")).toBe("unavailable");
  });

  it("the veto is on/off; a null floor is unavailable, not off", () => {
    expect(fmtRuleValue(row({ rule: "regime_veto", live: true, control: false }), "live")).toBe("on");
    expect(fmtRuleValue(row({ rule: "regime_veto", live: true, control: false }), "control")).toBe("off");
    expect(fmtRuleValue(row({ rule: "regime_size_floor", live: null }), "live")).toBe("unavailable");
  });
});

describe("entryStudyRuleFor", () => {
  it("finds the active entry study that pins a setting; none for an unpinned one", () => {
    const studies = MOCK_RULE_STUDIES.lab.studies;
    const hit = entryStudyRuleFor("PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", studies);
    expect(hit?.study.study_id).toBe("s3_entry_rules");
    expect(hit?.row.control).toBeNull();
    expect(entryStudyRuleFor("PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", studies)).toBeNull();
  });
});
