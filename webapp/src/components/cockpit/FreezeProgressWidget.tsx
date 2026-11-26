import type { ReactNode } from "react";
import { Link } from "react-router";
import { Loading, Tile } from "../ui";
import { isSourceLive, type CockpitData } from "../../hooks/useCockpitData";
import type { FreezeQuality, FreezeStatusAvailable, IndependenceStats, KellyPace } from "../../api/types";
import { fmtNum, fmtPct, fmtSignedUsd } from "../../format";
import { theme } from "../../theme";
import { ProgressMeter } from "./ProgressMeter";
import { Caption, makeCockpitWidget, sourceUnavailableReason } from "./shared";

/**
 * FreezeProgressWidget — the paper track record: closed main_pipeline paper
 * trades toward the target (the step-7 feature freeze it used to track ended
 * 2026-11-24), read from `GET /readiness` (pilots/readiness.py, which calls the
 * same functions as `scripts/feature_freeze_status.py` — the CLI stays the
 * canonical count). Also shows the agentic burn-in day count
 * (`/agentic/approvals.burnin`) and the track-record gate.
 *
 * Every block degrades on its own. An unavailable freeze block renders
 * "Track record unavailable — <reason>", never 0/50; a win rate or P&L
 * on fewer than LOW_SAMPLE_TRADES closed trades is labelled "low sample".
 */

// A display threshold for the "low sample" label (plan B2), not a gate: the
// target itself always comes from the payload's `target_trades`.
const LOW_SAMPLE_TRADES = 10;

const BUCKET_ORDER = ["<1d", "1-3d", "3-7d", ">=7d"] as const;

function DetailRow({ label, children, testId }: { label: string; children: ReactNode; testId: string }) {
  return (
    <div style={{ display: "contents" }}>
      <dt style={{ fontWeight: 600, color: theme.textSecondary }}>{label}</dt>
      <dd style={{ margin: 0, overflowWrap: "anywhere" }} data-testid={testId}>
        {children}
      </dd>
    </div>
  );
}

function independenceText(ind: IndependenceStats | { error: string } | undefined, qualityMissing: boolean): string {
  if (qualityMissing) return "— (quality report unavailable)";
  if (ind == null) return "— (not reported by this backend)";
  if ("error" in ind) return `— unavailable: ${ind.error}`;
  if (ind.effective_n == null) {
    const why = Object.values(ind.reasons ?? {}).join("; ");
    return `— effective N unknown for ${ind.n_trades} trades${why ? ` (${why})` : ""}`;
  }
  const ci = ind.effective_n_ci ? `, 95% CI ${fmtNum(ind.effective_n_ci.low, 1)}–${fmtNum(ind.effective_n_ci.high, 1)}` : "";
  return `effective N ${fmtNum(ind.effective_n, 1)} of n=${ind.n_trades} (${ind.n_clusters} entry sessions${ci})`;
}

function kellyPaceText(k: KellyPace | null | undefined): string {
  if (k == null) return "— (not reported)";
  if (k.status === "reached") return `reached${k.n_sample != null ? ` (${k.n_sample} trades)` : ""}`;
  if (k.status === "projected" && k.projected_date != null) {
    const pace = k.trades_per_week != null ? `, ${fmtNum(k.trades_per_week, 2)}/week` : "";
    return `projected ${k.projected_date}${pace}`;
  }
  return `— ${k.reason ?? "cannot be projected"}`;
}

/** The expanded track-record detail: every value is "—" with a reason when unmeasured. */
function TrackRecordDetails({
  f,
  quality,
  qualityError,
}: {
  f: FreezeStatusAvailable;
  quality: FreezeQuality | null;
  qualityError: string | null;
}) {
  const qMissing = quality == null;
  const missing = qualityError ? `— unavailable: ${qualityError}` : "—";
  const hp = quality?.holding_period;
  const reasons = quality ? Object.entries(quality.close_reasons) : [];
  const sector = quality?.sector_concentration;
  const kelly = f.kelly_pace;
  const unrec = f.entry_costs_unrecorded_open;
  return (
    <div style={{ marginTop: "var(--s-3)", fontSize: "var(--t-caption)" }} data-testid="freeze-details">
      <dl style={{ display: "grid", gridTemplateColumns: "max-content minmax(0, 1fr)", gap: "var(--s-1) var(--s-3)", margin: 0 }}>
        <DetailRow label="Independent bets" testId="freeze-independence">
          {independenceText(quality?.independence, qMissing)}
        </DetailRow>
        <DetailRow label="Holding period" testId="freeze-holding">
          {hp == null
            ? missing
            : BUCKET_ORDER.map((b) => `${b}: ${hp.buckets[b] ?? "—"}`).join(" · ")}
        </DetailRow>
        <DetailRow label="Close reasons" testId="freeze-close-reasons">
          {quality == null ? missing : reasons.length === 0 ? "none yet" : reasons.map(([r, c]) => `${r} ${c}`).join(" · ")}
        </DetailRow>
        <DetailRow label="Top sector" testId="freeze-top-sector">
          {sector == null
            ? missing
            : sector.top_sector == null
              ? "— no sector measured"
              : `${sector.top_sector} ${fmtPct(sector.top_sector_share, 0, { fromFraction: true })} of open cost basis`}
        </DetailRow>
        <DetailRow label="Kelly sample" testId="freeze-kelly-pace">
          {kellyPaceText(kelly)}
        </DetailRow>
        <DetailRow label="Entry costs unrecorded" testId="freeze-entry-costs">
          {unrec == null
            ? "— (not reported)"
            : unrec === 0
              ? "none on open positions"
              : `${unrec} open position${unrec === 1 ? "" : "s"}: realized P&L will be gross of entry costs`}
        </DetailRow>
      </dl>
      {kelly != null && (
        <ProgressMeter
          label="Kelly sample trades"
          value={kelly.n_sample}
          max={kelly.kelly_min_trades}
          testId="freeze-kelly-progress"
        />
      )}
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
  const remaining = Math.max(0, f.target_trades - n);
  const reached = n >= f.target_trades;

  return (
    <div data-testid="freeze-available">
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap" }}>
        <span className="num" style={{ fontSize: 26, fontWeight: 800 }} data-testid="freeze-count">
          {n} / {f.target_trades}
        </span>
        <span style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
          closed main_pipeline paper trades
        </span>
      </div>
      <ProgressMeter
        label="Closed pipeline trades toward the target"
        value={n}
        max={f.target_trades}
        valueText={`${n} of ${f.target_trades}`}
        testId="freeze-progress"
      />
      <div style={{ fontSize: "var(--t-caption)", fontWeight: 600, color: reached ? theme.growth : theme.textSecondary }} data-testid="freeze-verdict">
        {reached
          ? `Target of ${f.target_trades} reached`
          : `${remaining} more to the target of ${f.target_trades}`}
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
      <TrackRecordDetails f={f} quality={quality} qualityError={qualityError} />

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
        Track record unavailable — {sourceUnavailableReason(rd)}
      </div>
    );
  } else if (!readiness.freeze.available) {
    freeze = (
      <div data-testid="freeze-unavailable" style={{ color: theme.caution, fontWeight: 600, overflowWrap: "anywhere" }}>
        Track record unavailable — {readiness.freeze.reason}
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
