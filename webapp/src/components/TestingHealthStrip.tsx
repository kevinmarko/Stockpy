import type { ReactNode } from "react";
import { api } from "../api/client";
import type {
  TestingHealth,
  TestingHealthAttentionKind,
  TestingHealthBatchReview,
  TestingHealthLabScheduler,
  TestingHealthNightlyCi,
  TestingHealthState,
  TestingHealthTrackRecord,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { theme } from "../theme";
import { StateDot } from "./cockpit/shared";
import { Loading, Notice } from "./ui";

/**
 * TestingHealthStrip — "is the testing machinery running?" (GET /system/testing-health;
 * backend `pilots/testing_health.py`): the last nightly local-CI run, the paper track record,
 * the paper lab scheduler's last pass and the newest batch review, plus (full variant) the last
 * cycle's experiment steps. Shown on the Experiments tab (`variant="full"`) and as the Today
 * "Testing health" card (`variant="compact"`, no track-record tile: Today has its own card).
 *
 * Honesty (CONSTRAINT #4): an unknown state is a grey "?", never green; a deferred nightly run is
 * a warning, never green; a null count renders "—", never 0. The backend never sends blinded lab
 * or rule-study figures (an attention row's detail is null for those), and this strip derives no
 * outcome of its own. One fetch on mount; no polling (the inputs change once a night).
 */

export type TestingHealthVariant = "full" | "compact";

const muted = { color: theme.textMuted, fontSize: "var(--t-footnote)", overflowWrap: "anywhere" } as const;

/** ok / bad / unknown use the cockpit's StateDot; warn is an amber "!" (never the green dot). */
export function HealthDot({ state }: { state: TestingHealthState }) {
  if (state === "warn") {
    return (
      <span
        aria-label="warning"
        title="warning"
        style={{ color: theme.caution, fontWeight: 800, width: 14, display: "inline-block", textAlign: "center", flexShrink: 0 }}
      >
        !
      </span>
    );
  }
  return <StateDot state={state === "ok" || state === "bad" ? state : "unknown"} />;
}

/** "—" for a count the backend could not read (never 0). */
export function dash(v: number | null | undefined): string {
  return v == null || Number.isNaN(v) ? "—" : String(v);
}

function ageText(hours: number | null | undefined): string {
  if (hours == null || Number.isNaN(hours)) return "age unknown";
  if (hours < 1) return `${Math.max(1, Math.round(hours * 60))}m ago`;
  if (hours < 48) return `${Math.round(hours)}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

function Tile({
  testId,
  title,
  state,
  headline,
  children,
}: {
  testId: string;
  title: string;
  state: TestingHealthState;
  headline: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div
      data-testid={testId}
      data-state={state}
      style={{
        border: `1px solid ${theme.border}`,
        borderRadius: 8,
        padding: "var(--s-2) var(--s-3)",
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 2,
      }}
    >
      <div style={{ ...muted, fontWeight: 600, textTransform: "uppercase", letterSpacing: "0.04em" }}>{title}</div>
      <div style={{ display: "flex", gap: "var(--s-1)", alignItems: "baseline", fontWeight: 700, overflowWrap: "anywhere", minWidth: 0 }}>
        <HealthDot state={state} />
        <span style={{ minWidth: 0 }}>{headline}</span>
      </div>
      {children}
    </div>
  );
}

const NIGHTLY_HEADLINE: Record<TestingHealthNightlyCi["result"], string> = {
  passed: "Passed",
  failed: "Failed",
  deferred: "Deferred (nothing ran)",
  unknown: "Unknown",
};

/** Which Mac a run was on; null is the one serving the app. */
function ranOn(host: string | null | undefined): string {
  return host ?? "the Mac running this app";
}

function NightlyTile({ ci }: { ci: TestingHealthNightlyCi }) {
  return (
    <Tile testId="th-tile-nightly" title="Nightly CI" state={ci.state} headline={NIGHTLY_HEADLINE[ci.result] ?? "Unknown"}>
      <div style={muted}>{ci.age_hours != null ? ageText(ci.age_hours) : "no finished run on record"}</div>
      {(ci.host || ci.head) && (
        <div style={muted} data-testid="th-nightly-ran-on">
          {ci.host ? `Ran on ${ci.host}` : ""}
          {ci.head ? `${ci.host ? ", tested" : "Tested"} version ${ci.head.slice(0, 9)}` : ""}
        </div>
      )}
      {ci.failed_steps && ci.failed_steps.length > 0 && (
        <div style={{ ...muted, color: theme.decline }} data-testid="th-nightly-failed">
          Failed: {ci.failed_steps.join(", ")}
        </div>
      )}
      {ci.in_progress === true && (
        <div style={muted} data-testid="th-nightly-running">A run is in progress{ci.host ? ` on ${ranOn(null)}` : ""}</div>
      )}
      {ci.reason && <div style={muted} data-testid="th-nightly-reason">{ci.reason}</div>}
      {ci.other && (
        <div style={{ ...muted, ...(ci.other.result === "failed" ? { color: theme.decline } : {}) }} data-testid="th-nightly-other">
          {ci.other.result === "unknown"
            ? `${ci.host ? `On ${ranOn(ci.other.host)}: ` : ""}${ci.other.reason ?? "result unknown"}`
            : `Also on ${ranOn(ci.other.host)}: ${NIGHTLY_HEADLINE[ci.other.result].toLowerCase()}, ${ageText(ci.other.age_hours)}`}
        </div>
      )}
    </Tile>
  );
}

function TrackTile({ tr }: { tr: TestingHealthTrackRecord }) {
  const read = tr.closed != null;
  return (
    <Tile
      testId="th-tile-track"
      title="Track record"
      state={read ? "ok" : "unknown"}
      headline={<span className="num">{dash(tr.closed)} / {dash(tr.target)} closed</span>}
    >
      <div style={muted}>
        <span className="num">{dash(tr.open)}</span> open
        {tr.kelly_projected_date ? ` · Kelly sample ~${tr.kelly_projected_date}` : ""}
      </div>
      {tr.reason && <div style={muted} data-testid="th-track-reason">{tr.reason}</div>}
    </Tile>
  );
}

const ATTENTION_LABEL: Record<TestingHealthAttentionKind, string> = {
  held: "held",
  error: "error",
  sleeves_paused: "a lab sleeve is paused",
  sleeves_error: "sleeve error",
};

/** "L5 held", "L7 error"; the sleeve stage's rows ("sleeves") read "A lab sleeve is paused". */
function attentionText(study: string, kind: TestingHealthAttentionKind): string {
  const label = ATTENTION_LABEL[kind] ?? kind;
  if (study === "sleeves") return label.charAt(0).toUpperCase() + label.slice(1);
  return `${/^l\d+$/.test(study) ? study.toUpperCase() : study} ${label}`;
}

function LabTile({ lab }: { lab: TestingHealthLabScheduler }) {
  const counts = Object.entries(lab.counts ?? {}).sort((a, b) => b[1] - a[1]);
  const headline = lab.finished_at ? `Last pass ${ageText(lab.age_hours)}` : "No pass on record";
  return (
    <Tile testId="th-tile-lab" title="Lab scheduler" state={lab.state} headline={headline}>
      {counts.length > 0 && (
        <div style={muted} data-testid="th-lab-counts">
          {counts.map(([k, n]) => `${n} ${k.replace(/_/g, " ")}`).join(" · ")}
        </div>
      )}
      {lab.attention.length > 0 && (
        <ul style={{ margin: 0, paddingLeft: "1.1em", ...muted }} data-testid="th-lab-attention">
          {lab.attention.map((a, i) => (
            <li key={`${a.study}-${a.kind}-${i}`} style={{ color: a.kind === "held" || a.kind === "sleeves_paused" ? theme.caution : theme.decline }}>
              {attentionText(a.study, a.kind)}
              {a.detail ? `: ${a.detail}` : ""}
            </li>
          ))}
        </ul>
      )}
      {!lab.finished_at && lab.guards_log_last_at && (
        <div style={muted} data-testid="th-lab-guards-at">Last guard-log entry {lab.guards_log_last_at.slice(0, 10)}</div>
      )}
      {lab.reason && <div style={muted} data-testid="th-lab-reason">{lab.reason}</div>}
    </Tile>
  );
}

function batchState(b: TestingHealthBatchReview): TestingHealthState {
  if (!b.available || b.open == null) return "unknown";
  return b.open > 0 ? "bad" : "ok";
}

function BatchTile({ b }: { b: TestingHealthBatchReview }) {
  const headline = b.number != null ? `#${b.number}${b.date ? ` (${b.date})` : ""}` : "No review doc";
  return (
    <Tile testId="th-tile-batch" title="Batch review" state={batchState(b)} headline={headline}>
      {b.available && (
        <div style={muted}>
          <span className="num">{dash(b.findings_raised)}</span> raised · <span className="num">{dash(b.findings_listed)}</span> listed ·{" "}
          open <span className="num" data-testid="th-batch-open">{dash(b.open)}</span>
        </div>
      )}
      {b.open_reason && <div style={muted} data-testid="th-batch-open-reason">{b.open_reason}</div>}
      {b.reason && <div style={muted} data-testid="th-batch-reason">{b.reason}</div>}
    </Tile>
  );
}

const STEP_COLOR: Record<string, string> = {
  failed: theme.decline,
  timed_out: theme.decline,
  cancelled: theme.decline,
  skipped: theme.caution,
  not_reached: theme.caution,
};

function ExperimentStepsLine({ es }: { es: TestingHealth["experiment_steps"] }) {
  return (
    <div style={{ ...muted, marginTop: "var(--s-2)" }} data-testid="th-experiment-steps">
      Last cycle’s experiment steps:{" "}
      {!es.available || es.steps.length === 0 ? (
        <span>{es.reason ?? "unavailable"}</span>
      ) : (
        es.steps.map((s, i) => (
          <span key={s.name} title={s.error ?? undefined} style={{ color: STEP_COLOR[s.status] ?? theme.textMuted }}>
            {i > 0 ? " · " : ""}
            {s.name.replace(/_/g, " ")} {s.status.replace(/_/g, " ")}
          </span>
        ))
      )}
    </div>
  );
}

export function TestingHealthView({ data, variant = "full" }: { data: TestingHealth; variant?: TestingHealthVariant }) {
  return (
    <div
      data-testid="testing-health-strip"
      data-variant={variant}
      aria-label={variant === "full" ? "Testing health" : undefined}
      role={variant === "full" ? "region" : undefined}
      style={{ marginBottom: variant === "full" ? "var(--s-4)" : 0 }}
    >
      {variant === "full" && (
        <div style={{ fontWeight: 700, marginBottom: "var(--s-2)", color: theme.textPrimary }}>Testing health</div>
      )}
      {data.error && (
        <Notice variant="warn" style={{ marginBottom: "var(--s-2)" }} data-testid="th-error">
          {data.error}
        </Notice>
      )}
      <div className={`testing-health-grid testing-health-${variant}`}>
        <NightlyTile ci={data.nightly_ci} />
        {variant === "full" && <TrackTile tr={data.track_record} />}
        <LabTile lab={data.lab_scheduler} />
        <BatchTile b={data.batch_review} />
      </div>
      {variant === "full" && <ExperimentStepsLine es={data.experiment_steps} />}
    </div>
  );
}

export function TestingHealthStrip({ variant = "full" }: { variant?: TestingHealthVariant }) {
  const q = useApi<TestingHealth>(() => api.getTestingHealth(), []);
  const gap = { marginBottom: variant === "full" ? "var(--s-4)" : 0 };
  if (q.loading && !q.data) {
    return (
      <div style={gap} data-testid="th-loading">
        <Loading lines={1} />
      </div>
    );
  }
  if (!q.data) {
    return (
      <Notice variant="warn" style={gap} data-testid="th-fetch-error">
        Testing health unavailable: {q.error ?? "no response"}
      </Notice>
    );
  }
  return <TestingHealthView data={q.data} variant={variant} />;
}
