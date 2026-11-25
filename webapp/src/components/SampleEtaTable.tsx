import type { SampleEtaRow } from "../api/types";
import { theme } from "../theme";
import { pctOrUnavailable } from "./RuleStudiesPanel";
import { Table } from "./ui";

/**
 * Sample size and projected date per study arm (backlog F1): n toward the pre-registered planned n
 * and the date the planned n is reached at the trailing-window rate. Counts and dates only. It
 * never renders an effect, p-value or arm comparison: before the planned n the README allows
 * progress only. A missing date is shown as "unavailable" with the backend's reason, never guessed.
 */
export interface SampleEtaLine {
  key: string;
  label: string;
  row: SampleEtaRow;
  /** S1's second floor (distinct thinned dates); omitted for S2/S3. */
  dates?: { n: number | null; planned: number | null };
}

export function etaText(row: SampleEtaRow): string {
  if (row.reached) return "planned n reached";
  if (row.eta_date) {
    return row.after_hard_stop ? `${row.eta_date} (after the hard stop ${row.hard_stop_date ?? "—"})` : row.eta_date;
  }
  return `unavailable: ${row.eta_unavailable_reason ?? "no reason reported"}`;
}

const count = (v: number | null | undefined) => (v == null ? "unavailable" : String(v));

export function SampleEtaTable({
  lines,
  unit,
  plannedField,
  windowDays,
  minEntries,
  note,
  extraNote,
  testId,
}: {
  lines: SampleEtaLine[];
  unit: string;
  plannedField: string;
  windowDays: number;
  minEntries: number;
  note: string;
  extraNote?: string;
  testId: string;
}) {
  const withDates = lines.some((l) => l.dates != null);
  return (
    <div data-testid={testId}>
      <h4 style={{ fontSize: "var(--t-caption)", textTransform: "uppercase", letterSpacing: "0.05em", color: theme.textSecondary, margin: "0 0 var(--s-2)" }}>
        Sample size and projected date
      </h4>
      <div style={{ overflowX: "auto" }}>
        <Table style={{ width: "100%", fontSize: "var(--t-caption)" }}>
          <thead>
            <tr>
              <th style={{ textAlign: "left" }}>Arm</th>
              <th className="num">n ({unit})</th>
              <th className="num">Planned n</th>
              <th className="num">Progress</th>
              {withDates && <th className="num">Dates</th>}
              <th className="num">Rate / week</th>
              <th style={{ textAlign: "left" }}>Planned n reached</th>
            </tr>
          </thead>
          <tbody>
            {lines.map(({ key, label, row, dates }) => (
              <tr key={key} data-testid={`${testId}-${key}`}>
                <td style={{ fontWeight: 600 }}>{label}</td>
                <td className="num">{count(row.n)}</td>
                <td className="num">{row.planned_n == null ? "—" : String(row.planned_n)}</td>
                <td className="num">{row.progress == null ? "—" : pctOrUnavailable(row.progress, 0)}</td>
                {withDates && (
                  <td className="num">{dates == null ? "—" : `${count(dates.n)} of ${dates.planned ?? "—"}`}</td>
                )}
                <td className="num">{row.rate_per_week == null ? "—" : row.rate_per_week.toFixed(1)}</td>
                <td
                  style={{ color: row.eta_date || row.reached ? theme.textPrimary : theme.textMuted }}
                  data-testid={`${testId}-${key}-eta`}
                >
                  {etaText(row)}
                </td>
              </tr>
            ))}
          </tbody>
        </Table>
      </div>
      <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted, marginTop: "var(--s-1)" }}>
        Planned n from the registration ({plannedField}). Rate over the last {windowDays} days (shorter right after a
        study starts); fewer than {minEntries} in that window, or none, gives no date.{" "}
        {extraNote ? `${extraNote}. ` : ""}
        {note}
      </div>
    </div>
  );
}
