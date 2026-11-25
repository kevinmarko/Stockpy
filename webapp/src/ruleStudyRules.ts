import type { RuleStudy, RuleStudyEntryRuleCheck } from "./api/types";

/**
 * Display helpers for an entry rule study's (S3) live paper entry rules next to
 * its control arm's values (`RuleStudy.entry_rules_check`). Settings only, never outcomes, so
 * they are safe to show before a frozen read (no peeking).
 */

/** One check value for display: "off" for a null cap, "N days" for the earnings blackout,
 *  "on"/"off" for the veto. */
export function fmtRuleValue(row: RuleStudyEntryRuleCheck, which: "live" | "control"): string {
  if (which === "live" && !row.live_readable) return "unavailable";
  const v = which === "live" ? row.live : row.control;
  if (row.rule === "regime_veto") return v === true ? "on" : v === false ? "off" : "unavailable";
  if (v == null) return row.rule === "regime_size_floor" ? "unavailable" : "off";
  if (row.rule === "earnings_blackout_days") return `${v} days`;
  return String(v);
}

/** The active entry study whose control arm pins `settingKey`, with that rule's check row. */
export function entryStudyRuleFor(
  settingKey: string,
  studies: RuleStudy[],
): { study: RuleStudy; row: RuleStudyEntryRuleCheck } | null {
  for (const s of studies) {
    if (s.status !== "active" || s.kind !== "entry") continue;
    const row = s.entry_rules_check?.find((r) => r.setting === settingKey);
    if (row) return { study: s, row };
  }
  return null;
}
