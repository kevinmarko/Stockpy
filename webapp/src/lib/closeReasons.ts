/**
 * Close-reason codes shown as words. An unknown code is returned as-is, never guessed
 * (CONSTRAINT #4). Shared by the paper closed-trade table and the rule-study legs.
 */
const CLOSE_REASON_LABELS: Record<string, string> = {
  voided_rebase: "Voided (pre-re-base arm)",
  voided_pre_fix_seed: "Voided (pre-fix seed)",
};

export function closeReasonLabel(code: string): string {
  return CLOSE_REASON_LABELS[code] ?? code;
}
