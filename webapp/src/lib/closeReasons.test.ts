import { describe, expect, it } from "vitest";
import { closeReasonLabel } from "./closeReasons";

describe("closeReasonLabel", () => {
  it("labels the voided codes", () => {
    expect(closeReasonLabel("voided_rebase")).toBe("Voided (pre-re-base arm)");
    expect(closeReasonLabel("voided_pre_fix_seed")).toBe("Voided (pre-fix seed)");
  });
  it("returns unknown codes as-is", () => {
    expect(closeReasonLabel("atr_stop")).toBe("atr_stop");
    expect(closeReasonLabel("")).toBe("");
  });
});
