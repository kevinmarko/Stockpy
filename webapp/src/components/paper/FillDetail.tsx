import { memo } from "react";
import type { PaperOrderFill } from "../../api/types";
import { fmtNum } from "../../format";
import { theme } from "../../theme";

/**
 * One paper order's stored fill context (`PaperBrokerOrder.fill`, from
 * `paper_orders.fill_context_json` via `pilots/fill_impact.py::order_fill_summary`).
 *
 * Honesty: impact is shown only when the broker measured it; otherwise the broker's own reason
 * (fill at the displayed touch, ADV unknown, impact not modelled). An order with no stored context
 * (filled before contexts were recorded, or rejected) says so instead of showing 0 bps.
 */

/** A share of ADV as a percent; a real but tiny share is "<0.01%", never a "0.00%" that reads as zero. */
export function fmtAdvShare(frac: number | null | undefined): string {
  if (frac == null || !Number.isFinite(frac)) return "—";
  const pct = frac * 100;
  if (pct > 0 && pct < 0.01) return "<0.01%";
  return `${pct.toFixed(2)}%`;
}

/** The table cell: "2.5 bps" when measured, else "—" with the reason as a tooltip. */
export function fillImpactText(fill: PaperOrderFill | null | undefined): string {
  if (fill?.impact_bps == null) return "—";
  return `${fmtNum(fill.impact_bps, 1)} bps`;
}

export function fillImpactTitle(fill: PaperOrderFill | null | undefined): string {
  if (!fill) return "No fill context recorded for this order (a manual Quick Trade order, filled before contexts were stored, or not filled).";
  if (fill.impact_bps == null) return fill.impact_reason ?? "Impact not measured.";
  return fill.adv_participation != null
    ? `Square-root market impact charged; order was ${fmtAdvShare(fill.adv_participation)} of average daily volume.`
    : "Square-root market impact charged.";
}

function FillDetailImpl({ fill }: { fill: PaperOrderFill | null | undefined }) {
  if (!fill) {
    return (
      <div data-testid="fill-detail-empty" style={{ color: theme.textSecondary, fontSize: 13 }}>
        <strong style={{ color: theme.textPrimary, marginRight: 6 }}>Fill</strong>
        No fill context recorded for this order (a manual Quick Trade order, filled before contexts were stored, or not filled).
      </div>
    );
  }
  const rows: [string, string][] = [
    ["Market impact", fill.impact_bps != null ? `${fmtNum(fill.impact_bps, 2)} bps` : `— ${fill.impact_reason ?? "not measured"}`],
    ["Share of ADV", fill.adv_participation != null ? fmtAdvShare(fill.adv_participation) : "— ADV unknown"],
    ["Avg daily volume", fill.adv_shares != null ? `${Math.round(fill.adv_shares).toLocaleString()} sh` : "—"],
    [
      "Participation cap",
      fill.cap_qty != null
        ? `${fmtNum(fill.cap_qty, 2)} sh (${[fill.cap_basis, fill.cap_budget && `${fill.cap_budget} budget`].filter(Boolean).join(", ")})` +
          (fill.capped ? " — cut this order short" : "")
        : "— no cap (ADV unknown)",
    ],
    ["Liquidity tier", fill.liquidity_tier ?? "—"],
  ];
  return (
    <div data-testid="fill-detail" style={{ fontSize: 13, marginTop: 8 }}>
      <strong style={{ color: theme.textPrimary }}>Fill</strong>
      <dl style={{ margin: "4px 0 0", display: "grid", gridTemplateColumns: "auto 1fr", gap: "2px 12px" }}>
        {rows.map(([k, v]) => (
          <div key={k} style={{ display: "contents" }}>
            <dt style={{ color: theme.textSecondary }}>{k}</dt>
            <dd style={{ margin: 0, overflowWrap: "anywhere" }}>{v}</dd>
          </div>
        ))}
      </dl>
      {fill.notes.length > 0 && (
        <ul style={{ margin: "4px 0 0", paddingLeft: 18, color: theme.textSecondary }} data-testid="fill-detail-notes">
          {fill.notes.map((n, i) => <li key={i}>{n}</li>)}
        </ul>
      )}
    </div>
  );
}

export const FillDetail = memo(FillDetailImpl);
