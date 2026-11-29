import type { ReactNode } from "react";
import { Link } from "react-router";
import { api } from "../api/client";
import type {
  RuleStudiesResponse,
  RuleStudy,
  RuleStudyArmResult,
  RuleStudyPreregistered,
  RuleStudyProgress,
  RuleStudyReadState,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { useAutoPoll } from "../hooks/useAutoPoll";
import { fmtPct } from "../format";
import { theme } from "../theme";
import { exitRuleText } from "../ruleStudyRules";
import { ErrorState, InfoTip, Loading, Notice } from "./ui";

/**
 * Rule studies -- the pre-registered paper studies (`GET /strategy/rule-studies`,
 * `pilots/rule_studies.py`): status, live pause state, progress toward the planned n and read
 * point, the A-shadow agreement and, only once the read is FROZEN, the verdict.
 *
 * Returns arrive as FRACTIONS. A null metric renders "unavailable" (with its reason when the
 * payload has one), never 0 (CONSTRAINT #4). Every parameter shown comes from the payload's
 * `preregistered` block, never a literal. Parameters are read-only: pre-registration means a
 * change is a docs + code change. Live rule tunables are edited only on the Paper Broker screen.
 */

export const CONTROLS_LINK = "/paper-broker#trade-quality-controls";

/** A study card whose parameters and progress block were read (only a failed read lacks them). */
export type ReadableStudy = RuleStudy & { preregistered: RuleStudyPreregistered; progress: RuleStudyProgress };

export function isReadable(s: RuleStudy): s is ReadableStudy {
  return s.preregistered != null && s.progress != null;
}

export function stateLabel(state: string): string {
  return (STATE_LABEL as Record<string, string>)[state] ?? state;
}

export function stateTip(state: string): string {
  return (STATE_TIP as Record<string, string>)[state] ?? "Unrecognised read state.";
}
const MONO = { fontFamily: "monospace" } as const;

const STATE_LABEL: Record<RuleStudyReadState, string> = {
  collecting: "Collecting",
  read_point_reached_unfrozen: "Read point reached, not frozen",
  read_pending: "Read pending",
  frozen: "Frozen",
  frozen_unreadable: "Frozen read unreadable",
  data_unavailable: "Data unavailable",
};

const STATE_TIP: Record<RuleStudyReadState, string> = {
  collecting: "Still gathering entries. No difference, mean or verdict is computed before the read point.",
  read_point_reached_unfrozen:
    "The pre-registered read point is reached, but the read has not been frozen yet. Results are shown only from the frozen read.",
  read_pending: "The read point is reached but the read cannot be frozen yet.",
  frozen: "The read is frozen: the verdict below is final for this study.",
  frozen_unreadable: "A frozen read exists but could not be parsed, so no results are shown.",
  data_unavailable:
    "The legs store or the real main_pipeline closes could not be read. Numbers that depend on the unreadable data show as unavailable; the rest (and weeks elapsed, which is date-derived) stay real.",
};

/**
 * The reason a null progress number is unavailable. read_state_detail is a data-failure reason only
 * in the data_unavailable state; in any other state (e.g. frozen) it describes the read, not why a
 * number is missing.
 */
function progressUnreadableReason(s: RuleStudy): string {
  return s.read_state === "data_unavailable" && s.read_state_detail ? s.read_state_detail : "progress unreadable";
}

export function unavailable(reason?: string | null): string {
  return reason ? `unavailable: ${reason}` : "unavailable";
}

export function numOrUnavailable(v: number | null | undefined, digits?: number): string {
  if (v == null || !Number.isFinite(v)) return "unavailable";
  return digits == null ? String(v) : v.toFixed(digits);
}

export function pctOrUnavailable(v: number | null | undefined, digits = 2, signed = false): string {
  if (v == null || !Number.isFinite(v)) return "unavailable";
  return fmtPct(v, digits, { fromFraction: true, signed });
}

/** A labelled progress bar. `value`/`max` null renders "unavailable: reason" with no bar (never an empty 0 bar). */
export function Meter({
  label,
  value,
  max,
  text,
  reason,
  testId,
}: {
  label: string;
  value: number | null | undefined;
  max: number | null | undefined;
  text: string;
  reason?: string | null;
  testId?: string;
}) {
  const known = value != null && Number.isFinite(value) && max != null && Number.isFinite(max) && max > 0;
  const frac = known ? Math.max(0, Math.min(1, (value as number) / (max as number))) : 0;
  return (
    <div data-testid={testId} style={{ marginBottom: "var(--s-2)" }}>
      <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)", fontSize: "var(--t-caption)" }}>
        <span style={{ color: theme.textSecondary }}>{label}</span>
        <span style={{ ...MONO, color: known ? theme.textPrimary : theme.textMuted }}>
          {known ? text : unavailable(reason)}
        </span>
      </div>
      {known && (
        <div
          role="progressbar"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={max as number}
          aria-valuenow={value as number}
          style={{ height: 6, borderRadius: 3, background: theme.surface2, border: `1px solid ${theme.border}`, overflow: "hidden" }}
        >
          <div style={{ width: `${frac * 100}%`, height: "100%", background: theme.growth }} />
        </div>
      )}
    </div>
  );
}

export function RuleStudiesPanel() {
  const { data, loading, error, status, reload } = useApi<RuleStudiesResponse>(() => api.getRuleStudies(), []);
  useAutoPoll(reload, "observability", { hasError: error != null });

  return (
    <section
      style={{
        border: `1px solid ${theme.borderStrong}`,
        padding: "var(--s-4)",
        borderRadius: 8,
        marginBottom: "var(--s-4)",
      }}
      data-testid="rule-studies-panel"
    >
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", marginBottom: "var(--s-2)" }}>
        <h2 style={{ fontSize: "var(--t-title)", margin: 0, color: theme.textPrimary }}>Rule studies</h2>
        <InfoTip
          triggerClassName="chip"
          content="Pre-registered paper studies of an exit or entry rule. Each arm is a shadow leg of the same entry, so arms are compared like for like. No results are computed before the read point, and none are shown until the read is frozen."
        >
          ?
        </InfoTip>
      </div>
      {loading && !data && <Loading lines={3} />}
      {!loading && error && <ErrorState message={error} status={status} onRetry={reload} />}
      {!error && data && <RuleStudiesBody data={data} />}
    </section>
  );
}

function RuleStudiesBody({ data }: { data: RuleStudiesResponse }) {
  if (data.error) {
    return (
      <Notice variant="warn" data-testid="rule-studies-error">
        {data.error}
      </Notice>
    );
  }
  if (data.studies.length === 0) {
    return <div className="empty">No rule studies are registered.</div>;
  }
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-4)" }}>
      {data.studies.map((s) => (
        <StudyCard key={s.study_id} study={s} />
      ))}
    </div>
  );
}

export function PauseBanner({ study: s }: { study: ReadableStudy }) {
  const p = s.preregistered;
  const armA = p.arms[p.control_arm];
  const unreadable = s.pause_reason === "control_setting_unavailable";
  return (
    <Notice variant="warn" data-testid={`rule-study-pause-${s.study_id}`} style={{ marginBottom: "var(--s-3)" }}>
      <div>
        <strong>Paused.</strong>{" "}
        {unreadable ? (
          <>live setting unreadable — paused (fails closed).</>
        ) : !p.control_setting ? (
          <>the live entry rules no longer match arm {p.control_arm}&apos;s ({s.pause_reason ?? "reason unavailable"}).</>
        ) : (
          <>
            Live {p.control_setting} is {numOrUnavailable(s.live_control_value)} but arm {p.control_arm} is{" "}
            {numOrUnavailable(armA)}.
          </>
        )}{" "}
        No new legs open; existing legs run to exit.{" "}
        <Link to={CONTROLS_LINK}>Open the trade quality controls</Link>
      </div>
    </Notice>
  );
}

/** Dispatch: an unreadable card, an "exit" (ATR-stop arms) card, or a generic card for any other kind. */
function StudyCard({ study: s }: { study: RuleStudy }) {
  if (!isReadable(s)) return <UnreadableStudyCard study={s} />;
  if (s.kind !== "exit") return <GenericStudyCard study={s} />;
  return <ExitStudyCard study={s} />;
}

function CardHeader({ study: s }: { study: RuleStudy }) {
  return (
    <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap", marginBottom: "var(--s-2)" }}>
      <h3 style={{ fontSize: "var(--t-body)", margin: 0, color: theme.textPrimary }}>{s.title ?? s.study_id}</h3>
      <InfoTip triggerClassName="chip" content={stateTip(s.read_state)}>
        <span data-testid={`rule-study-state-${s.study_id}`}>{stateLabel(s.read_state)}</span>
      </InfoTip>
      {s.paused && <span className="chip">Paused</span>}
      {s.status && <span className="chip">{s.status}</span>}
    </div>
  );
}

const CARD_STYLE = { border: `1px solid ${theme.border}`, borderRadius: 6, padding: "var(--s-3)", background: theme.surface2 } as const;

function UnreadableStudyCard({ study: s }: { study: RuleStudy }) {
  return (
    <div style={CARD_STYLE} data-testid={`rule-study-${s.study_id}`}>
      <CardHeader study={s} />
      <Notice variant="warn" data-testid={`rule-study-unreadable-${s.study_id}`}>
        {unavailable(s.read_state_detail ?? "study could not be read")}. No progress or results shown.
      </Notice>
    </div>
  );
}

/** Any study kind this panel has no dedicated view for: status, pause, entries, weeks and read state only. */
function GenericStudyCard({ study: s }: { study: ReadableStudy }) {
  const p = s.preregistered;
  const pr = s.progress;
  const progressReason = progressUnreadableReason(s);
  return (
    <div style={CARD_STYLE} data-testid={`rule-study-${s.study_id}`}>
      <CardHeader study={s} />
      {s.paused && (
        <Notice variant="warn" data-testid={`rule-study-pause-${s.study_id}`} style={{ marginBottom: "var(--s-3)" }}>
          <strong>Paused</strong> ({s.pause_reason ?? "reason unavailable"}). No new legs open; existing legs run to exit.{" "}
          <Link to={CONTROLS_LINK}>Open the trade quality controls</Link>
        </Notice>
      )}
      <Meter
        label="Entries"
        value={pr.entries}
        max={p.planned_entries}
        text={`${pr.entries} of ${p.planned_entries} planned`}
        reason={progressReason}
      />
      <Meter
        label="Weeks elapsed"
        value={pr.weeks_elapsed}
        max={p.hard_stop_weeks}
        text={`${pr.weeks_elapsed} of ${p.hard_stop_weeks} weeks (hard stop)`}
        reason={progressReason}
      />
      {s.read_state_detail && (
        <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>{s.read_state_detail}</div>
      )}
      <Notice variant="info" data-testid={`rule-study-unsupported-${s.study_id}`} style={{ marginTop: "var(--s-3)" }}>
        The results view for &ldquo;{s.kind}&rdquo; studies is not supported in this panel yet. Its pre-registration and
        read are in {s.doc_path}.
      </Notice>
    </div>
  );
}

function ExitStudyCard({ study: s }: { study: ReadableStudy }) {
  const p = s.preregistered;
  const pr = s.progress;
  const treatmentArms = Object.keys(p.arms).filter((a) => a !== p.control_arm);
  const frozen = s.read_state === "frozen";
  const sa = pr.shadow_agreement;
  const progressReason = progressUnreadableReason(s);

  return (
    <div style={CARD_STYLE} data-testid={`rule-study-${s.study_id}`}>
      <CardHeader study={s} />

      {s.paused && <PauseBanner study={s} />}

      <div data-testid={`rule-study-progress-${s.study_id}`}>
        <Meter
          label="Entries"
          value={pr.entries}
          max={p.planned_entries}
          text={`${pr.entries} of ${p.planned_entries} planned`}
          reason={progressReason}
        />
        {treatmentArms.map((arm) => {
          const v = pr.divergent_pairs_in_cohort?.[arm];
          return (
            <Meter
              key={arm}
              label={`Divergent pairs, arm ${arm} (${p.arms[arm]})`}
              value={v}
              max={p.min_divergent}
              text={`${v} of ${p.min_divergent} needed`}
              reason={progressReason}
            />
          );
        })}
        <Meter
          label="Weeks elapsed"
          value={pr.weeks_elapsed}
          max={p.hard_stop_weeks}
          text={`${pr.weeks_elapsed} of ${p.hard_stop_weeks} weeks (hard stop)`}
          reason={progressReason}
        />
        {sa == null ? (
          <Meter label="A-shadow agreement" value={null} max={null} text="" reason={progressReason} testId={`rule-study-agreement-${s.study_id}`} />
        ) : sa.rate == null ? (
          <Meter label="A-shadow agreement" value={null} max={null} text="" reason={sa.reason ?? "no rate yet"} testId={`rule-study-agreement-${s.study_id}`} />
        ) : (
          <Meter
            label="A-shadow agreement"
            value={sa.rate}
            max={1}
            text={`${pctOrUnavailable(sa.rate, 1)} of ${numOrUnavailable(sa.comparable)} comparable closes, needs ${pctOrUnavailable(sa.threshold, 0)}`}
            testId={`rule-study-agreement-${s.study_id}`}
          />
        )}
        <div style={{ fontSize: "var(--t-caption)", color: theme.textSecondary, display: "flex", justifyContent: "space-between", gap: "var(--s-2)" }}>
          <span>Legs lost (row_lost) share</span>
          <span style={MONO} data-testid={`rule-study-rowlost-${s.study_id}`}>
            {pr.row_lost_share == null
              ? unavailable(progressReason)
              : Object.keys(p.arms)
                  .map((a) => `${a} ${pctOrUnavailable(pr.row_lost_share?.[a], 1)}`)
                  .join(", ")}
          </span>
        </div>
      </div>

      {!frozen && (
        <div style={{ marginTop: "var(--s-3)", fontSize: "var(--t-caption)", color: theme.textMuted }} data-testid={`rule-study-noresults-${s.study_id}`}>
          {s.read_state_detail && <div>{s.read_state_detail}</div>}
          <div>No results until the read is frozen.</div>
          {pr.read_point_reason && <div>Read point: {pr.read_point_reason}.</div>}
        </div>
      )}

      {frozen && <FrozenResults study={s} />}

      <details style={{ marginTop: "var(--s-3)" }} data-testid={`rule-study-prereg-${s.study_id}`}>
        <summary style={{ cursor: "pointer", fontSize: "var(--t-caption)", color: theme.textSecondary }}>
          Pre-registered parameters (read-only)
        </summary>
        <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: "var(--s-2) 0" }}>
          Pre-registered — changing these is a docs + code change ({s.doc_path})
        </p>
        <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }}>
          <tbody>
            {[
              ["Start date", p.start_date],
              ["Arms", Object.entries(p.arms).map(([a, m]) => `${a}=${m}`).join(", ")],
              ["Control arm", p.control_arm],
              ["Control setting", p.control_setting],
              ["Live control value", numOrUnavailable(s.live_control_value)],
              ["Planned entries", String(p.planned_entries)],
              ["Min divergent pairs per arm", String(p.min_divergent)],
              ["Hard stop (weeks)", String(p.hard_stop_weeks)],
              ["Min A-shadow agreement", pctOrUnavailable(p.min_shadow_agreement, 0)],
              ["Min comparable closes", String(p.min_comparable_closes)],
              ["One-sided alpha", String(p.one_sided_alpha)],
              ["Bootstrap draws", String(p.bootstrap_draws)],
            ].map(([k, v]) => (
              <tr key={k}>
                <td style={{ color: theme.textSecondary }}>{k}</td>
                <td style={{ ...MONO, textAlign: "right" }}>{v}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}

function ArmRow({ arm, r, level, label }: { arm: string; r: RuleStudyArmResult; level: number | null; label?: string }) {
  const lbText =
    r.lower_bound == null
      ? "unavailable"
      : `${pctOrUnavailable(r.lower_bound, 2, true)}${level != null ? ` (${(level * 100).toFixed(1)}%)` : ""}`;
  const color = r.verdict === "ADOPT" ? theme.growth : r.verdict === "KEEP" ? theme.textPrimary : theme.decline;
  return (
    <tr data-testid={`rule-study-arm-${arm}`}>
      <td>
        {arm} ({label ?? r.multiple})
        {r.row_lost_warning && (
          <InfoTip triggerClassName="chip" triggerStyle={{ marginLeft: 4 }} content="Too many legs lost their rows for this arm or the control: read with caution.">
            row loss
          </InfoTip>
        )}
      </td>
      <td style={{ ...MONO, textAlign: "right" }}>
        {r.divergent} / {r.pairs}
      </td>
      <td style={{ ...MONO, textAlign: "right" }}>{pctOrUnavailable(r.mean_d, 2, true)}</td>
      <td style={{ ...MONO, textAlign: "right" }} title={r.lower_bound == null ? r.inference_note ?? "unavailable" : undefined}>
        {lbText}
        {r.lower_bound == null && r.inference_note && (
          <div style={{ color: theme.textMuted, fontFamily: "inherit" }}>{r.inference_note}</div>
        )}
      </td>
      <td style={{ ...MONO, textAlign: "right" }}>
        {pctOrUnavailable(r.p5_arm, 2, true)} vs {pctOrUnavailable(r.p5_control, 2, true)}
      </td>
      <td style={{ color, fontWeight: 600 }}>{r.verdict ?? "unavailable"}</td>
      <td style={{ color: theme.textSecondary }}>{r.verdict_reason ?? "unavailable"}</td>
    </tr>
  );
}

export function FrozenResults({ study: s }: { study: ReadableStudy }) {
  const fr = s.frozen_read;
  const results = fr?.results ?? null;
  const p = s.preregistered;
  // An exit-rules study (S5): every arm shares k_act, so an arm is named by its rule, not a multiple.
  const exitRules = s.kind === "exit_rules";
  const armName = (arm: string, multiple: number | null | undefined): string =>
    exitRules
      ? `${exitRuleText(p.exit_profiles?.[arm])}, ${multiple ?? "unavailable"}×`
      : String(multiple ?? "unavailable");
  let body: ReactNode;
  if (!fr || !results || Object.keys(results).length === 0) {
    body = <div className="empty">The frozen read carries no per-arm results.</div>;
  } else {
    body = (
      <div style={{ overflowX: "auto" }}>
        <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid={`rule-study-verdicts-${s.study_id}`}>
          <thead>
            <tr>
              <th style={{ textAlign: "left" }}>{exitRules ? "Arm (exit rule, stop multiple)" : "Arm (stop multiple)"}</th>
              <th style={{ textAlign: "right" }}>Divergent / pairs</th>
              <th style={{ textAlign: "right" }}>Mean d vs {p.control_arm}</th>
              <th style={{ textAlign: "right" }}>Lower bound (level)</th>
              <th style={{ textAlign: "right" }}>5th pct: arm vs control</th>
              <th style={{ textAlign: "left" }}>Verdict</th>
              <th style={{ textAlign: "left" }}>Reason</th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(results).map(([arm, r]) => (
              <ArmRow key={arm} arm={arm} r={r} level={r.lower_bound_level ?? null} label={exitRules ? armName(arm, r.multiple) : undefined} />
            ))}
          </tbody>
        </table>
      </div>
    );
  }
  const rec = fr?.recommended_arm ?? null;
  // "Keep the control" is a conclusion only when every arm was actually measured (ADOPT/KEEP);
  // UNDERPOWERED, SHADOW_INVALID or a null verdict means the read measured nothing for that arm.
  const allMeasured =
    results != null &&
    Object.keys(results).length > 0 &&
    Object.values(results).every((r) => r.verdict === "ADOPT" || r.verdict === "KEEP");
  return (
    <div style={{ marginTop: "var(--s-3)" }}>
      <h4 style={{ fontSize: "var(--t-caption)", textTransform: "uppercase", letterSpacing: "0.05em", color: theme.textSecondary, margin: "0 0 var(--s-2)" }}>
        Frozen verdict
      </h4>
      {body}
      <div style={{ marginTop: "var(--s-2)", fontSize: "var(--t-caption)", color: theme.textPrimary }} data-testid={`rule-study-recommended-${s.study_id}`}>
        {rec != null
          ? `Recommended arm: ${rec} (${armName(rec, p.arms[rec])}). The operator decides.`
          : allMeasured
            ? exitRules
              ? `No arm is recommended: keep the live exits (arm ${p.control_arm}, ${armName(p.control_arm, p.arms[p.control_arm])}). The operator decides.`
              : `No arm is recommended: keep the control value (arm ${p.control_arm} = ${p.arms[p.control_arm] ?? "unavailable"}). The operator decides.`
            : "No arm is recommended: the read did not measure every arm (see each arm's reason), so it reaches no conclusion. The operator decides."}
      </div>
    </div>
  );
}
