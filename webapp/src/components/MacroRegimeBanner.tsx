import { api } from "../api/client";
import type { ObservabilitySummary } from "../api/types";
import { useApi } from "../hooks/useApi";
import { EmptyState, ErrorState, Loading, Notice } from "./ui";
import { fmtNum, fmtPct } from "../format";
import { theme } from "../theme";

/**
 * Macro-regime banner widget -- self-contained (fetches its own data via
 * `api.getObservabilitySummary()`, no required props) so it can be dropped
 * into any screen, including the Create Data App `/app/:slug` renderer.
 *
 * Reads ONLY the `regime` (`RegimeOverlay`) key of `ObservabilitySummary`.
 * Renders a single-row summary (market regime, VIX and the HMM risk-on
 * probability, "unavailable" when the snapshot has none) plus a warn-variant
 * `Notice` when a macro kill event is BOTH real AND enforced -- per
 * `RegimeOverlay.macro_kill_switch`'s own doc comment, new BUY orders are
 * actually paused for macro reasons only when `macro_kill_switch` AND
 * `macro_regime_gate_enabled` are BOTH `true`. `kill_switch_active` (the
 * operator's separate, manual global kill-switch file) is a DIFFERENT
 * mechanism and is deliberately never read here -- conflating the two would
 * misreport why (or whether) new orders are actually paused.
 */
export function MacroRegimeBanner() {
  const { data, loading, error, status, reload } = useApi<ObservabilitySummary>(
    () => api.getObservabilitySummary("1M", 30),
    []
  );

  if (loading) return <Loading lines={1} />;
  if (error) return <ErrorState message={error} status={status} onRetry={reload} />;

  const regime = data?.regime;
  if (!regime || regime.reason) {
    return (
      <EmptyState
        title="No macro-regime telemetry yet"
        hint={regime?.reason ?? "Populates once a pipeline cycle writes a state snapshot."}
      />
    );
  }

  // Unknown gate state must be disclosed: missing macro data forces the kill
  // switch on (CLAUDE.md), so silence here would read as an all-clear.
  const gateUnknown = regime.macro_kill_switch == null || regime.macro_regime_gate_enabled == null;
  const macroPaused = regime.macro_kill_switch === true && regime.macro_regime_gate_enabled === true;

  return (
    <div data-testid="macroRegime-widget">
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: "var(--s-4)",
          flexWrap: "wrap",
        }}
      >
        <div>
          <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>Market Regime</div>
          <div style={{ fontSize: "var(--t-subhead)", fontWeight: 700 }}>
            {regime.market_regime ?? "—"}
          </div>
        </div>
        <div>
          <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>VIX</div>
          <div style={{ fontSize: "var(--t-subhead)", fontWeight: 700 }}>{fmtNum(regime.vix, 1)}</div>
        </div>
        <div>
          <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>HMM risk-on</div>
          <div style={{ fontSize: "var(--t-subhead)", fontWeight: 700 }} data-testid="macroRegime-hmm">
            {regime.hmm_risk_on_probability == null
              ? "unavailable"
              : fmtPct(regime.hmm_risk_on_probability, 0, { fromFraction: true })}
          </div>
        </div>
      </div>

      {gateUnknown && (
        <Notice variant="warn" style={{ marginTop: "var(--s-3)" }} data-testid="macroRegime-gate-unknown">
          <span>
            Macro gate status unknown — the snapshot doesn't say whether the macro kill switch is on or the gate is
            enforced. Missing macro data forces the kill switch on, so treat new BUY orders as possibly paused.
          </span>
        </Notice>
      )}

      {macroPaused && (
        <Notice variant="warn" style={{ marginTop: "var(--s-3)" }} data-testid="macroRegime-kill-switch-notice">
          <span>Macro kill switch active — new BUY orders are paused.</span>
        </Notice>
      )}
    </div>
  );
}
