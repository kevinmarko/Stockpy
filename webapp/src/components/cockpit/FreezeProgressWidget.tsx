import { Link } from "react-router";
import { Loading, Tile } from "../ui";
import { isSourceLive, type CockpitData } from "../../hooks/useCockpitData";
import type { FreezeStatusAvailable } from "../../api/types";
import { fmtPct, fmtSignedUsd } from "../../format";
import { theme } from "../../theme";
import { Caption, makeCockpitWidget, sourceUnavailableReason } from "./shared";

/**
 * FreezeProgressWidget — how far the platform is from ending the feature
 * freeze, read from `GET /readiness` (pilots/readiness.py, which calls the
 * same functions as `scripts/feature_freeze_status.py` — the CLI stays the
 * canonical count). Also shows the agentic burn-in day count
 * (`/agentic/approvals.burnin`) and the track-record gate.
 *
 * Every block degrades on its own. An unavailable freeze block renders
 * "Freeze progress unavailable — <reason>", never 0/30; a win rate or P&L
 * on fewer than LOW_SAMPLE_TRADES closed trades is labelled "low sample".
 */

// A display threshold for the "low sample" label (plan B2), not a gate: the
// freeze minimum itself always comes from the payload's `min_trades`.
const LOW_SAMPLE_TRADES = 10;

function ProgressBar({ n, min, target }: { n: number; min: number; target: number }) {
  const scale = Math.max(target, min, n, 1);
  const pct = (v: number) => `${Math.min(100, (v / scale) * 100)}%`;
  return (
    <div
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={min}
      aria-valuenow={n}
      aria-label={`${n} of ${min} closed pipeline trades`}
      style={{ position: "relative", height: 10, borderRadius: 999, background: theme.surface2, border: `1px solid ${theme.border}`, margin: "var(--s-2) 0 var(--s-1)" }}
    >
      <div style={{ width: pct(n), height: "100%", borderRadius: 999, background: n >= min ? theme.growth : theme.accent }} />
      {/* minimum marker */}
      <div title={`minimum ${min}`} style={{ position: "absolute", top: -3, bottom: -3, left: pct(min), width: 2, background: theme.textSecondary }} />
    </div>
  );
}

function FreezeBlock({ f }: { f: FreezeStatusAvailable }) {
  const n = f.closed_pipeline_trades;
  // Win rate and P&L are computed only over trades with a measured P&L
  // (feature_freeze_status.summarize), so that is the sample size to label.
  const nMeasured = Math.max(0, n - f.unmeasured_pnl_trades);
  const lowSample = nMeasured < LOW_SAMPLE_TRADES;
  const quality = "error" in f.quality ? null : f.quality;
  const qualityError = "error" in f.quality ? f.quality.error : null;
  const nUnmarked = quality?.open_summary.n_unmarked ?? 0;
  const remaining = Math.max(0, f.min_trades - n);

  return (
    <div data-testid="freeze-available">
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap" }}>
        <span className="num" style={{ fontSize: 26, fontWeight: 800 }} data-testid="freeze-count">
          {n} / {f.min_trades}
        </span>
        <span style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
          closed main_pipeline trades · target {f.target_trades}
        </span>
      </div>
      <ProgressBar n={n} min={f.min_trades} target={f.target_trades} />
      <div style={{ fontSize: "var(--t-caption)", fontWeight: 600, color: f.freeze_can_end ? theme.growth : theme.caution }} data-testid="freeze-verdict">
        {f.freeze_can_end
          ? "Minimum reached — ending the freeze is the operator's call"
          : `Still frozen — ${remaining} more to the minimum`}
      </div>

      <div className="tiles" style={{ marginTop: "var(--s-3)" }}>
        <Tile
          label={lowSample ? `Win rate · low sample (n=${nMeasured})` : "Win rate"}
          value={f.win_rate == null ? "unavailable" : fmtPct(f.win_rate, 1, { fromFraction: true })}
        />
        <Tile
          label={lowSample ? `Realized P&L · low sample (n=${nMeasured})` : "Realized P&L"}
          value={f.total_realized_pnl == null ? "unavailable" : fmtSignedUsd(f.total_realized_pnl)}
          tone={f.total_realized_pnl == null ? undefined : f.total_realized_pnl >= 0 ? "pos" : "neg"}
        />
      </div>
      {f.unmeasured_pnl_trades > 0 && (
        <Caption>
          {f.unmeasured_pnl_trades} closed trade{f.unmeasured_pnl_trades === 1 ? " has" : "s have"} no measurable P&L and
          {f.unmeasured_pnl_trades === 1 ? " is" : " are"} not in the total.
        </Caption>
      )}

      <div style={{ marginTop: "var(--s-3)", fontSize: "var(--t-caption)" }} data-testid="freeze-open">
        {f.open_pipeline_positions == null ? (
          <span data-testid="freeze-open-unavailable">
            Open pipeline positions unavailable — {f.open_positions_error ?? "the read failed"}
          </span>
        ) : (
          <>
            <strong>{f.open_pipeline_positions.length}</strong> open pipeline position
            {f.open_pipeline_positions.length === 1 ? "" : "s"}
            {f.open_pipeline_positions.length > 0 && `: ${f.open_pipeline_positions.join(", ")}`}
          </>
        )}
        {nUnmarked > 0 && (
          <span style={{ color: theme.caution }} data-testid="freeze-unmarked">
            {" "}· {nUnmarked} unmarked (no stored price)
          </span>
        )}
      </div>
      {qualityError && <Caption>Quality report unavailable — {qualityError}</Caption>}

      {f.excluded_pipeline_trades.length > 0 && (
        <details style={{ marginTop: "var(--s-2)", fontSize: "var(--t-caption)" }} data-testid="freeze-excluded">
          <summary style={{ cursor: "pointer" }}>
            {f.excluded_pipeline_trades.length} trade{f.excluded_pipeline_trades.length === 1 ? "" : "s"} excluded by the
            operator (not counted)
          </summary>
          <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: "var(--s-4)" }}>
            {f.excluded_pipeline_trades.map((t, i) => (
              <li key={`${t.trade_id ?? "?"}-${i}`} style={{ overflowWrap: "anywhere" }}>
                <strong>{t.symbol ?? "unknown symbol"}</strong>
                {t.trade_id != null ? ` (#${t.trade_id})` : ""} — {t.reason}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function FreezeProgressInner({ data }: { data: CockpitData }) {
  const rd = data.readiness;
  const ap = data.approvals;
  const readiness = isSourceLive(rd) ? rd.data : null;

  let freeze;
  if (!readiness && rd.loading && rd.data == null) {
    freeze = <Loading lines={2} />;
  } else if (!readiness) {
    freeze = (
      <div data-testid="freeze-unavailable" style={{ color: theme.caution, fontWeight: 600 }}>
        Freeze progress unavailable — {sourceUnavailableReason(rd)}
      </div>
    );
  } else if (!readiness.freeze.available) {
    freeze = (
      <div data-testid="freeze-unavailable" style={{ color: theme.caution, fontWeight: 600, overflowWrap: "anywhere" }}>
        Freeze progress unavailable — {readiness.freeze.reason}
      </div>
    );
  } else {
    freeze = <FreezeBlock f={readiness.freeze} />;
  }

  // Burn-in (agentic Reviewer verdict).
  let burnin: string;
  const apData = isSourceLive(ap) ? ap.data : null;
  if (!apData) {
    burnin = ap.loading && ap.data == null ? "loading…" : `unknown — ${sourceUnavailableReason(ap)}`;
  } else if (apData.burnin == null) {
    burnin = "not started — the Reviewer has not run yet";
  } else {
    const b = apData.burnin;
    const days =
      b.review_days == null || b.required_days == null
        ? `days unknown${b.review_days != null ? ` (${b.review_days} reviewed)` : ""}`
        : `${b.review_days} / ${b.required_days} days`;
    burnin = `${days}${b.ready ? " · READY (advice only)" : ""}`;
  }

  // Track-record gate.
  let track: string;
  if (!readiness) {
    track = rd.loading && rd.data == null ? "loading…" : `unknown — ${sourceUnavailableReason(rd)}`;
  } else if (!readiness.track_record.available) {
    track = `unavailable — ${readiness.track_record.reason}`;
  } else {
    const t = readiness.track_record;
    track =
      t.days_elapsed < 0
        ? `starts in ${-t.days_elapsed} days (${t.start_date}) · gate ${t.gate_days} days`
        : `${t.days_elapsed} / ${t.gate_days} days${t.gate_met ? " · gate met" : ""}`;
  }

  return (
    <div data-testid="freeze-progress-widget">
      {freeze}
      <div className="list" style={{ marginTop: "var(--s-3)", borderTop: `1px solid ${theme.border}` }}>
        <div className="row" style={{ padding: "var(--s-1-5) 0", gap: "var(--s-2)", alignItems: "flex-start" }}>
          <span style={{ fontWeight: 600, fontSize: "var(--t-caption)", whiteSpace: "nowrap" }}>Agentic burn-in</span>
          <span style={{ fontSize: "var(--t-caption)", textAlign: "right", overflowWrap: "anywhere" }} data-testid="freeze-burnin">{burnin}</span>
        </div>
        <div className="row" style={{ padding: "var(--s-1-5) 0", gap: "var(--s-2)", alignItems: "flex-start" }}>
          <span style={{ fontWeight: 600, fontSize: "var(--t-caption)", whiteSpace: "nowrap" }}>Track-record gate</span>
          <span style={{ fontSize: "var(--t-caption)", textAlign: "right", overflowWrap: "anywhere" }} data-testid="freeze-track-record">{track}</span>
        </div>
      </div>
      <Caption>
        The CLI <code>python scripts/feature_freeze_status.py</code> is the canonical count. Burn-in detail:{" "}
        <Link to="/agentic">Agent</Link>.
      </Caption>
    </div>
  );
}

export const FreezeProgressWidget = makeCockpitWidget(FreezeProgressInner, ["readiness", "approvals"], "FreezeProgressWidget");
