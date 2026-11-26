import { useId } from "react";
import { theme } from "../../theme";

/**
 * ProgressMeter — a labelled native `<progress max value>`.
 *
 * The label is a real `<label for>` tied to the element, so a screen reader announces
 * "<label>, <value> of <max>". Styling is `.fe-progress` in index.css (appearance: none, with
 * the -webkit- and -moz- fill rules kept separate).
 *
 * Honesty (CONSTRAINT #4): an unknown or unusable value renders NO bar and "—" — never an empty
 * bar that reads as 0 %, and never an indeterminate one. `value` above `max` is clamped to `max`
 * for the bar only; the text shows the real numbers.
 */
export function ProgressMeter({
  label,
  value,
  max,
  valueText,
  testId,
}: {
  label: string;
  value: number | null | undefined;
  max: number | null | undefined;
  /** Visible text next to the label; defaults to "value / max" or "—". */
  valueText?: string;
  testId?: string;
}) {
  const id = useId();
  const known = value != null && max != null && Number.isFinite(value) && Number.isFinite(max) && max > 0 && value >= 0;
  return (
    <div data-testid={testId} style={{ margin: "var(--s-1) 0" }}>
      <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)", fontSize: "var(--t-caption)" }}>
        <label htmlFor={id} style={{ color: theme.textSecondary }}>
          {label}
        </label>
        <span className="num" data-testid={testId ? `${testId}-text` : undefined}>
          {valueText ?? (known ? `${value} / ${max}` : "—")}
        </span>
      </div>
      {known && (
        <progress
          id={id}
          className={`fe-progress${value >= max ? " fe-progress--done" : ""}`}
          max={max}
          value={Math.min(value, max)}
        />
      )}
    </div>
  );
}
