import { theme } from "../../theme";

/**
 * The cell an M1-withheld outcome renders as (a module-sleeve trip entered after M1's
 * cutoff, while M1's read is not frozen: `outcome_withheld` on the row). The backend sends
 * the outcome fields as null; this shows "withheld" with the backend's reason as a tooltip,
 * never "$0.00", "NaN" or a blank that reads as a measured value.
 */
export function OutcomeWithheld({ reason, testId }: { reason: string; testId?: string }) {
  return (
    <span title={reason} aria-label={`withheld: ${reason}`} data-testid={testId} style={{ color: theme.textMuted, fontStyle: "italic" }}>
      withheld
    </span>
  );
}
