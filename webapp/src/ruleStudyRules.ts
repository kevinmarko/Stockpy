import type { RuleStudy, RuleStudyArmDef, RuleStudyEntryRuleCheck } from "./api/types";

/**
 * Plain-language helpers for an entry rule study's arm rules (S3) and the live
 * paper entry rules they are compared with. Settings only, never outcomes, so
 * they are safe to show before a frozen read (no peeking).
 */

type EntryRules = NonNullable<RuleStudyArmDef["entry_rules"]>;

/** e.g. "no entry caps · regime floor 0.25 · no regime veto", or
 *  "sector cap 2 · daily, run-up and earnings blackout rules off · regime floor 0.25 · no regime veto". */
export function entryRulesSummary(rules: EntryRules | null | undefined): string {
  if (!rules) return "rules unavailable";
  const on: string[] = [];
  const off: string[] = [];
  if (rules.max_new_entries_per_day == null) off.push("daily");
  else on.push(`daily cap ${rules.max_new_entries_per_day}`);
  if (rules.max_positions_per_sector == null) off.push("sector");
  else on.push(`sector cap ${rules.max_positions_per_sector}`);
  if (rules.max_runup_20d == null) off.push("run-up");
  else on.push(`run-up cap ${rules.max_runup_20d}`);
  // Arm H's rule. Older backends omit the field; it is then treated as off,
  // which is what the registry default is.
  const blackout = rules.earnings_blackout_days ?? null;
  if (blackout == null) off.push("earnings blackout");
  else on.push(`earnings blackout ${blackout}d`);
  const caps =
    on.length === 0
      ? ["no entry caps"]
      : [...on, ...(off.length ? [`${joinWords(off)} ${off.length > 1 ? "rules" : "rule"} off`] : [])];
  const floor = rules.regime_size_floor == null ? "regime floor unavailable" : `regime floor ${rules.regime_size_floor}`;
  return [...caps, floor, rules.regime_veto ? "regime veto on" : "no regime veto"].join(" · ");
}

function joinWords(words: string[]): string {
  if (words.length <= 1) return words.join("");
  return `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

/** One check value for display: "off" for a null cap, "on"/"off" for the veto. */
export function fmtRuleValue(row: RuleStudyEntryRuleCheck, which: "live" | "control"): string {
  if (which === "live" && !row.live_readable) return "unavailable";
  const v = which === "live" ? row.live : row.control;
  if (row.rule === "regime_veto") return v === true ? "on" : v === false ? "off" : "unavailable";
  if (v == null) return row.rule === "regime_size_floor" ? "unavailable" : "off";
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
