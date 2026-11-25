import { describe, expect, it } from "vitest";
import { describeExtReason, isExtReason, sessionLabel } from "./extReasons";

describe("extReasons", () => {
  it("labels known codes, with or without the reason= and live: prefixes", () => {
    expect(describeExtReason("ext_spread_too_wide")).toBe("Bid/ask spread too wide");
    expect(describeExtReason("reason=ext_stale_quote")).toBe("Extended-hours quote too old");
    expect(describeExtReason("live:ext_quote_outage")).toBe("Live extended-hours quote outage (S3)");
  });

  it("shows an unknown code as-is and a missing one as a dash", () => {
    expect(describeExtReason("ext_brand_new_code")).toBe("ext_brand_new_code");
    expect(describeExtReason("runup_20d_above_max")).toBe("runup_20d_above_max");
    expect(describeExtReason(null)).toBe("—");
  });

  it("detects ext reasons through prefixes", () => {
    expect(isExtReason("reason=ext_no_quote")).toBe(true);
    expect(isExtReason("live:ext_quote_outage")).toBe(true);
    expect(isExtReason("runup_20d_above_max")).toBe(false);
    expect(isExtReason(undefined)).toBe(false);
  });

  it("never turns a missing session into Regular", () => {
    expect(sessionLabel(null)).toBe("unknown");
    expect(sessionLabel(undefined)).toBe("unknown");
    expect(sessionLabel("regular")).toBe("Regular");
    expect(sessionLabel("pre")).toBe("Pre-market");
    expect(sessionLabel("post")).toBe("After-hours");
  });
});
