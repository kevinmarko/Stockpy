import { describe, expect, it } from "vitest";
import { entryStudyRuleFor, exitRuleText, fmtRuleValue } from "./ruleStudyRules";
import { MOCK_RULE_STUDIES } from "./api/mock";
import type { RuleStudyEntryRuleCheck } from "./api/types";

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

  it("the earnings blackout reads in days, and off when null", () => {
    const eb = row({ rule: "earnings_blackout_days", label: "Earnings blackout", setting: "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS" });
    expect(fmtRuleValue(eb, "live")).toBe("off");
    expect(fmtRuleValue({ ...eb, live: 5 }, "live")).toBe("5 days");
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
    // S3's control pins the earnings blackout too (arm H puts it back), off in arm A.
    expect(entryStudyRuleFor("PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", studies)?.row.control).toBeNull();
    // The ATR stop is an exit setting: no entry study pins it.
    expect(entryStudyRuleFor("PAPER_PIPELINE_ATR_STOP_MULTIPLE", studies)).toBeNull();
  });
});

describe("exitRuleText", () => {
  it("names the rule from the profile, the session count from the profile itself", () => {
    expect(exitRuleText({ trailing: false, time_stop_sessions: null })).toBe("fixed ATR stop");
    expect(exitRuleText({ trailing: true, time_stop_sessions: null })).toBe("fixed ATR stop + trailing stop");
    expect(exitRuleText({ trailing: false, time_stop_sessions: 15 })).toBe("fixed ATR stop + 15-session time stop");
  });

  it("a missing profile is unavailable, never a guessed rule", () => {
    expect(exitRuleText(null)).toBe("rule unavailable");
    expect(exitRuleText(undefined)).toBe("rule unavailable");
  });
});
