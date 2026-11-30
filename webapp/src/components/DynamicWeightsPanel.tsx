import { api } from "../api/client";
import type {
  DynamicWeights,
  DynamicWeightsMode,
  DynamicWeightsModule,
  DynamicWeightsStatus,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { fmtNum, fmtPbo, fmtPct, timeAgo } from "../format";
import { theme } from "../theme";
import { HelpTip } from "./HelpTip";
import { ErrorState, Loading, Notice } from "./ui";

/** One-line meaning of each mode, shown next to the badge. */
export const MODE_MEANING: Record<DynamicWeightsMode, string> = {
  off: "Off: static weights only, nothing is computed.",
  shadow:
    "Shadow: proposed weights are computed and recorded every cycle, but scores still use the base weights. Nothing changes yet.",
  on: "On: the applied weights replace the base weights in every score.",
};

const STATUS_MEANING: Record<DynamicWeightsStatus, string> = {
  ok: "Evidence is current for every module.",
  partial: "Some modules have no usable evidence yet; they use the gate prior or stay at their base weight.",
  stale: "The newest evidence could not be refreshed; the last good weights are being held.",
  unavailable: "No weights could be computed; every module stays at its base weight.",
};

function statusColor(s: DynamicWeightsStatus): string {
  if (s === "ok") return theme.growth;
  if (s === "unavailable") return theme.decline;
  return theme.caution;
}

function verdictColor(v: string | null): string {
  if (v === "deployable") return theme.growth;
  if (v === "failed") return theme.decline;
  return theme.textSecondary;
}

/** "—" for a null, never 0. */
const w = (v: number | null | undefined) => fmtNum(v, 1);

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <span style={{ display: "inline-flex", gap: 4, whiteSpace: "nowrap" }}>
      <span style={{ color: theme.textMuted }}>{label}</span>
      <span style={{ fontVariantNumeric: "tabular-nums" }}>{value}</span>
    </span>
  );
}

function GateLine({ m }: { m: DynamicWeightsModule }) {
  const g = m.gate;
  if (!g) {
    return (
      <div data-testid="dw-gate" style={{ color: theme.textMuted }}>
        Gate: — (not applicable)
      </div>
    );
  }
  return (
    <div data-testid="dw-gate" style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-1) var(--s-3)", alignItems: "baseline" }}>
      <span>
        Gate:{" "}
        <strong style={{ color: verdictColor(g.verdict) }}>
          {g.verdict ? g.verdict.replace(/_/g, " ") : "—"}
        </strong>
        {g.proxy ? " (proxy)" : ""}
      </span>
      {/* A single-trial PBO is the gate's 0.0 convention, not a measurement. */}
      <Stat label="PBO" value={fmtPbo(g.pbo, g.pbo_basis, 2)} />
      <Stat label="DSR" value={fmtNum(g.dsr, 2)} />
      <Stat label="Sharpe" value={fmtNum(g.sharpe, 2)} />
      <Stat label="MaxDD" value={fmtPct(g.max_drawdown, 0, { fromFraction: true })} />
      <Stat label="run" value={g.run_date ?? "—"} />
    </div>
  );
}

function IcLine({ m }: { m: DynamicWeightsModule }) {
  const ic = m.ic;
  if (!ic) {
    return (
      <div data-testid="dw-ic" style={{ color: theme.textMuted }}>
        Live IC: — (not applicable)
      </div>
    );
  }
  return (
    <div data-testid="dw-ic" style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-1) var(--s-3)", alignItems: "baseline" }}>
      <span>
        Live IC: <strong>{ic.status ?? "—"}</strong>
      </span>
      <Stat label="mean IC" value={fmtNum(ic.mean_ic, 3)} />
      <Stat label="t_NW" value={fmtNum(ic.t_nw, 2)} />
      <Stat label="n_eff" value={fmtNum(ic.n_eff, 1)} />
    </div>
  );
}

function ModuleRow({ m }: { m: DynamicWeightsModule }) {
  return (
    <li
      data-testid={`dw-module-${m.module}`}
      style={{
        listStyle: "none",
        borderTop: `1px solid ${theme.border}`,
        padding: "var(--s-3) 0",
        fontSize: "var(--t-footnote)",
        lineHeight: 1.5,
        display: "flex",
        flexDirection: "column",
        gap: "var(--s-1)",
      }}
    >
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-2)", alignItems: "baseline", justifyContent: "space-between" }}>
        <span style={{ fontWeight: 700, fontSize: "var(--t-body)", overflowWrap: "anywhere" }}>{m.module}</span>
        <span style={{ display: "inline-flex", gap: "var(--s-2)", alignItems: "center" }}>
          {m.pinned && <span className="chip">pinned</span>}
          <span data-testid="dw-multiplier" style={{ fontVariantNumeric: "tabular-nums", fontWeight: 700 }}>
            x{fmtNum(m.multiplier, 2)}
          </span>
        </span>
      </div>
      <div data-testid="dw-weights" style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-1) var(--s-3)" }}>
        <Stat label="base" value={w(m.base_weight)} />
        <Stat label="proposed" value={w(m.proposed_weight)} />
        <Stat label="applied" value={w(m.applied_weight)} />
      </div>
      <GateLine m={m} />
      <IcLine m={m} />
      {m.reasons.length > 0 && (
        <ul data-testid="dw-reasons" style={{ margin: 0, paddingLeft: 18, color: theme.textSecondary }}>
          {m.reasons.map((r, i) => (
            <li key={i}>{r}</li>
          ))}
        </ul>
      )}
    </li>
  );
}

/** The panel body for an already-loaded payload (exported for tests). */
export function DynamicWeightsBody({ data }: { data: DynamicWeights }) {
  const mode = data.mode;
  return (
    <div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-2)", alignItems: "center" }}>
        <span className="chip" data-testid="dw-mode" style={{ textTransform: "uppercase" }}>
          {mode ?? "mode unknown"}
        </span>
        <span
          className="chip"
          data-testid="dw-status"
          style={{ color: statusColor(data.status), borderColor: statusColor(data.status) }}
        >
          {data.status}
        </span>
        {data.computed_at && (
          <span style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>
            computed {timeAgo(data.computed_at)}
            {data.computed_for ? ` for ${data.computed_for}` : ""}
          </span>
        )}
      </div>
      <p data-testid="dw-mode-meaning" style={{ margin: "var(--s-2) 0 0", fontSize: "var(--t-footnote)", color: theme.textSecondary }}>
        {mode ? MODE_MEANING[mode] : "The engine did not report a mode."} {STATUS_MEANING[data.status]}
      </p>

      {data.status === "unavailable" ? (
        <Notice variant="warn" style={{ marginTop: "var(--s-3)" }}>
          <span data-testid="dw-reason">{data.reason ?? "Dynamic weights are unavailable."}</span>
        </Notice>
      ) : (
        data.reason && (
          <Notice variant="info" style={{ marginTop: "var(--s-3)" }}>
            <span data-testid="dw-reason">{data.reason}</span>
          </Notice>
        )
      )}

      {data.modules.length > 0 && (
        <ul style={{ margin: "var(--s-3) 0 0", padding: 0 }} data-testid="dw-modules">
          {data.modules.map((m) => (
            <ModuleRow key={m.module} m={m} />
          ))}
        </ul>
      )}

      {data.scope_notes.length > 0 && (
        <div data-testid="dw-scope-notes" style={{ marginTop: "var(--s-3)", fontSize: "var(--t-footnote)", color: theme.textMuted }}>
          <div style={{ fontWeight: 700 }}>Scope limits</div>
          <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: 18 }}>
            {data.scope_notes.map((n, i) => (
              <li key={i}>{n}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/**
 * DynamicWeightsPanel — read-only "Dynamic weights" panel on the Strategy
 * Matrix screen, from `GET /strategy/dynamic-weights`: the engine's mode and
 * status, and per module the base / proposed / applied weight, gate verdict,
 * live IC and reasons. Nothing here changes a weight.
 *
 * Honesty: a value the engine could not measure is `null` and renders "—",
 * never 0. An unavailable block shows its reason, not an empty table.
 */
export function DynamicWeightsPanel() {
  const { data, loading, error, status, reload } = useApi<DynamicWeights>(
    () => api.getDynamicWeights(),
    [],
  );
  return (
    <section className="card card-pad" data-testid="dynamic-weights-panel">
      <div style={{ display: "flex", alignItems: "center", gap: "var(--s-2)" }}>
        <h2 style={{ fontSize: "var(--t-subhead)", margin: 0 }}>Dynamic weights</h2>
        <HelpTip
          ariaLabel="About dynamic weights"
          content="Each module's base weight is scaled by a multiplier built from its validation gate verdict and its measured live predictive power (IC). Read-only: this panel never changes a weight. See the Strategy Matrix help for the full explanation."
        />
      </div>
      <p style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", margin: "var(--s-1) 0 var(--s-3)", lineHeight: 1.5 }}>
        How the signal weights would adjust from validation evidence. The mode is set on the server by the operator.
      </p>
      {loading && !data ? (
        <Loading lines={2} />
      ) : error ? (
        <ErrorState message={error} status={status} onRetry={reload} />
      ) : data ? (
        <DynamicWeightsBody data={data} />
      ) : null}
    </section>
  );
}
