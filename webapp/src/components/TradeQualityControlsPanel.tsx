import { useEffect, useState } from "react";
import { Link, useLocation } from "react-router";
import { api } from "../api/client";
import type { RuleStudy, TunableField, TunablesUpdateResult } from "../api/types";
import { useApi } from "../hooks/useApi";
import { useMutation } from "../hooks/useMutation";
import { Button, Notice } from "./ui";
import { DangerousConfirmDialog } from "./GenericSettingsEditor";
import { buildConfirmMap, isFieldEditable, saveOutcomeMessage } from "../settingsLiveness";
import { theme } from "../theme";
import { entryStudyRuleFor, fmtRuleValue } from "../ruleStudyRules";

/**
 * Trade-quality controls for the main_pipeline paper path, in one place.
 *
 * The entry cap, sector cap and ATR stop (#1224), the earnings blackout and
 * 20-day run-up filter (#1236) and the calibrated HMM regime measure (#1227)
 * ship on by default since #1249 (operator, 2026-11-21: "all features that
 * we build must be on"). Until now they were only reachable as unlabelled rows
 * in the Feature Flags screen's "Write & Execution Gates" group. This panel
 * shows which are on, at what value, and lets the operator switch one off, or
 * back on at its shipped default, through the same typed confirmation and the
 * same `PUT /settings/feature-flags` the Feature Flags screen uses.
 *
 * The three entry caps (daily, sector, run-up) ship OFF since 2026-11-25
 * (operator: "no caps"; S3 amendment 8). Their "Turn on" value is the value
 * S3's arm measures for that cap (G daily 3, B sector 2, C run-up 0.10), not a
 * shipped default. The earnings blackout and the stop re-entry cooldown ship
 * off too since 2026-11-25 (operator: entry filters removed); the blackout's
 * "Turn on" offers 5 days, the value it shipped with until then, and the
 * cooldown has no button of its own. The ATR stop and the calibrated regime
 * still ship on and "Turn on" restores their shipped default (settings.py).
 * tests/test_pilots_api_feature_flags_kinds.py pins these. Any other value is
 * set in Feature Flags.
 */

interface ControlDef {
  key: string;
  label: string;
  summary: string;
  /** Value offered by "Turn on": the shipped default; for the three entry caps
   *  (shipped off) the value S3's arm measures; for the earnings blackout
   *  (shipped off) the 5 days it shipped with until 2026-11-25. `null` = none. */
  proposed: number | boolean | null;
  format: (v: number) => string;
  /** Read only while another control is on (the stop's re-entry cooldown). */
  dependsOn?: string;
}

const ATR_KEY = "PAPER_PIPELINE_ATR_STOP_MULTIPLE";
const RUNUP_KEY = "PAPER_PIPELINE_MAX_RUNUP_20D";
const ANCHOR_ID = "trade-quality-controls";

/** The note a registered, active rule study puts under the control it reads (null = none). */
export function studyNote(
  key: string,
  studies: RuleStudy[],
): { kind: "running" | "paused"; text: string } | null {
  const study = studies.find(
    (s) => s.status === "active" && s.preregistered?.control_setting === key,
  );
  if (!study || !study.preregistered) return entryStudyNote(key, studies);
  const { control_arm, arms } = study.preregistered;
  const armValue = arms[control_arm];
  if (study.paused) {
    const live =
      study.live_control_value === null || study.live_control_value === undefined
        ? "The live value cannot be read"
        : `The live value is ${study.live_control_value}`;
    return {
      kind: "paused",
      text: `Study ${study.study_id} is paused. ${live}, arm ${control_arm} is ${armValue}: set it back to ${armValue} to resume. No new legs open; existing legs run to exit.`,
    };
  }
  return {
    kind: "running",
    text: `Study ${study.study_id} is running with arm ${control_arm} = ${armValue}. Changing this pauses the study: no new legs open, existing legs run to exit.`,
  };
}

/** The note an active ENTRY study (S3) puts under an entry rule its control arm pins
 *  (daily cap, sector cap, run-up cap): the control arm's value and the live match. */
function entryStudyNote(key: string, studies: RuleStudy[]): { kind: "running" | "paused"; text: string } | null {
  const hit = entryStudyRuleFor(key, studies);
  if (!hit) return null;
  const { study, row } = hit;
  const arm = study.preregistered?.control_arm ?? "A";
  const want = fmtRuleValue(row, "control");
  if (row.matches === false || row.matches == null) {
    const live = row.matches == null ? "The live value cannot be read" : `The live value is ${fmtRuleValue(row, "live")}`;
    return {
      kind: "paused",
      text: `Study ${study.study_id} needs this at arm ${arm}'s value (${want}). ${live}, so the study is paused: no new legs open, existing legs run to exit.`,
    };
  }
  return {
    kind: study.paused ? "paused" : "running",
    text: `Study ${study.study_id}'s control, arm ${arm}, has this ${want === "off" ? "off" : `at ${want}`}, matching live. Changing it pauses the study: no new legs open, existing legs run to exit.${study.paused ? " (The study is paused for another reason.)" : ""}`,
  };
}

const days = (v: number) => `${v} day${v === 1 ? "" : "s"}`;

export const TRADE_QUALITY_CONTROLS: ControlDef[] = [
  {
    key: "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
    label: "Daily entry cap",
    summary: "At most N new BUY fills per US/Eastern day, best Kelly Target first.",
    proposed: 3,
    format: (v) => `${v} per day`,
  },
  {
    key: "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    label: "Sector cap",
    summary: "At most N open positions per dashboard sector (unknown sector is one capped bucket).",
    proposed: 2,
    format: (v) => `${v} per sector`,
  },
  {
    key: "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
    label: "ATR stop",
    summary: "Close a position when price ≤ entry − m × ATR(14).",
    proposed: 2.5,
    format: (v) => `${v} × ATR`,
  },
  {
    key: "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS",
    label: "Re-entry cooldown after a stop",
    summary: "No new BUY of a stopped-out symbol for N ET days. Read only while the ATR stop is on.",
    proposed: null,
    format: days,
    dependsOn: "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
  },
  {
    key: "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS",
    label: "Earnings blackout",
    summary: "Withhold a BUY when the next scheduled report is 0..N days away. Fails closed on stale earnings data.",
    proposed: 5,
    format: days,
  },
  {
    key: "PAPER_PIPELINE_MAX_RUNUP_20D",
    label: "20-day run-up filter",
    summary: "Withhold a BUY whose 20-day run-up (ROC_20) is above the ceiling; a missing ROC_20 is withheld too.",
    proposed: 0.1,
    format: (v) => `≤ +${(v * 100).toFixed(0)}%`,
  },
  {
    key: "HMM_REGIME_CALIBRATION_ENABLED",
    label: "Calibrated regime measure",
    summary: "Replaces the raw HMM P(bull) for sizing, the RISK ON downgrade, the kill-switch agreement and the BUY veto at once.",
    proposed: true,
    format: (v) => String(v),
  },
];

type Status =
  | { kind: "unavailable" }
  | { kind: "off" }
  | { kind: "on"; text: string }
  | { kind: "inactive"; text: string };

/** Honest status: a null/missing value is "unavailable", never read as off. */
export function controlStatus(def: ControlDef, byKey: Map<string, TunableField>): Status {
  const field = byKey.get(def.key);
  if (!field || field.value === null || field.value === undefined) return { kind: "unavailable" };
  const v = field.value;
  if (typeof v === "boolean") return v ? { kind: "on", text: "On" } : { kind: "off" };
  if (typeof v !== "number" || !Number.isFinite(v)) return { kind: "unavailable" };
  if (def.dependsOn) {
    const parent = byKey.get(def.dependsOn)?.value;
    const text = def.format(v);
    if (typeof parent !== "number" || parent <= 0) return { kind: "inactive", text };
    return { kind: "on", text };
  }
  return v > 0 ? { kind: "on", text: def.format(v) } : { kind: "off" };
}

function offValue(def: ControlDef): number | boolean {
  return typeof def.proposed === "boolean" ? false : 0;
}

const STATUS_STYLE: Record<Status["kind"], { color: string; label: (s: Status) => string }> = {
  on: { color: theme.growth, label: (s) => (s.kind === "on" ? s.text : "On") },
  off: { color: theme.textSecondary, label: () => "Off" },
  unavailable: { color: theme.caution, label: () => "Unavailable" },
  inactive: {
    color: theme.textMuted,
    label: (s) => (s.kind === "inactive" ? `${s.text} (inactive: stop off)` : "Inactive"),
  },
};

export function TradeQualityControlsPanel() {
  const flags = useApi(() => api.getFeatureFlags());
  // Async wrapper: a missing/throwing client becomes a rejection ("study status
  // unavailable"), never a crash. Studies only add notes; editing never depends on them.
  const studies = useApi(async () => api.getRuleStudies());
  const location = useLocation();
  useEffect(() => {
    if (location.hash !== `#${ANCHOR_ID}`) return;
    // react-router does not scroll to a hash on its own; jsdom lacks scrollIntoView.
    document.getElementById(ANCHOR_ID)?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [location.hash]);
  const studiesUnavailable =
    studies.error !== null || (studies.data !== null && studies.data.error !== null);
  const studyList: RuleStudy[] = studies.data?.studies ?? [];
  // A study whose own card failed (no preregistered block) can't say which control it reads, so
  // the ATR row warns instead of going silent.
  const someStudyUnreadable = studyList.some((s) => s.preregistered == null);
  const [pending, setPending] = useState<{ key: string; value: number | boolean } | null>(null);
  const [outcome, setOutcome] = useState<
    { variant: "success" | "info" | "warn"; text: string } | null
  >(null);
  const mutation = useMutation(
    (values: Record<string, number | boolean>, confirm: Record<string, string>) =>
      api.updateFeatureFlags(values, confirm),
  );

  const fields: TunableField[] = flags.data
    ? flags.data.groups.flatMap((g) => g.fields)
    : [];
  const byKey = new Map(fields.map((f) => [f.key, f]));

  const statuses = TRADE_QUALITY_CONTROLS.map((d) => controlStatus(d, byKey));
  const primary = TRADE_QUALITY_CONTROLS.filter((d) => !d.dependsOn);
  const onCount = primary.filter((d) => controlStatus(d, byKey).kind === "on").length;

  const confirmWrite = async () => {
    if (!pending) return;
    const { key, value } = pending;
    const res: TunablesUpdateResult | undefined = await mutation.run(
      { [key]: value },
      buildConfirmMap([key]),
    );
    setPending(null);
    if (!res) return;
    const reason = res.rejected?.[key];
    if (reason) {
      setOutcome({ variant: "warn", text: `${key} was not saved: ${reason}.` });
    } else {
      setOutcome(saveOutcomeMessage(res) ?? { variant: "info", text: "Nothing was written." });
    }
    flags.reload();
  };

  return (
    <div
      id={ANCHOR_ID}
      data-testid="trade-quality-controls"
      style={{
        padding: 20,
        background: theme.surface,
        borderRadius: 8,
        border: `1px solid ${theme.border}`,
        display: "flex",
        flexDirection: "column",
        gap: 12,
      }}
    >
      <div>
        <h2 style={{ fontSize: 18, fontWeight: 600, margin: "0 0 4px 0" }}>
          🛡️ Trade-quality controls
        </h2>
        <div style={{ color: theme.textSecondary, fontSize: 13 }}>
          Rules that decide which <code>main_pipeline</code> paper orders go. They never change a
          size and never touch the Robinhood queue.
          {flags.data && (
            <>
              {" "}
              <strong data-testid="trade-quality-on-count" style={{ color: theme.textPrimary }}>
                {onCount} of {primary.length} on.
              </strong>
            </>
          )}
        </div>
        <div style={{ color: theme.textMuted, fontSize: 12, marginTop: 4 }}>
          The daily, sector and run-up caps ship off (no caps); &quot;Turn on&quot; offers the
          value the S3 rule study measures for that cap. The earnings blackout and the re-entry
          cooldown ship off too; the blackout&apos;s &quot;Turn on&quot; offers the 5 days it used to ship
          with. The ATR stop and the calibrated regime ship on, and &quot;Turn on&quot; restores their
          shipped default. Set any other value in Feature Flags.
        </div>
      </div>

      {flags.loading && !flags.data && (
        <div style={{ color: theme.textSecondary, fontSize: 13 }}>Loading controls…</div>
      )}
      {flags.error && !flags.data && (
        <Notice variant="warn" data-testid="trade-quality-error">
          Couldn&apos;t read the controls: {flags.error}
        </Notice>
      )}

      {flags.data && (
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          {TRADE_QUALITY_CONTROLS.map((def, i) => {
            const st = statuses[i];
            const field = byKey.get(def.key);
            const editable = field ? isFieldEditable(field) : false;
            const style = STATUS_STYLE[st.kind];
            let action: { label: string; value: number | boolean } | null = null;
            if (!def.dependsOn && field && st.kind !== "unavailable") {
              if (st.kind === "on") action = { label: "Turn off", value: offValue(def) };
              else if (def.proposed !== null) {
                action = {
                  label:
                    typeof def.proposed === "boolean"
                      ? "Turn on"
                      : `Turn on at ${def.format(def.proposed)}`,
                  value: def.proposed,
                };
              }
            }
            const note = studyNote(def.key, studyList);
            return (
              <div key={def.key} style={{ display: "flex", flexDirection: "column", gap: 4 }}>
              <div
                data-testid={`trade-quality-row-${def.key}`}
                style={{
                  display: "flex",
                  flexWrap: "wrap",
                  gap: 12,
                  alignItems: "center",
                  justifyContent: "space-between",
                  padding: "10px 12px",
                  borderRadius: 6,
                  background: theme.surface2,
                }}
              >
                <div style={{ flex: "1 1 260px", minWidth: 0 }}>
                  <div style={{ fontWeight: 600, fontSize: 14 }}>{def.label}</div>
                  <div style={{ color: theme.textSecondary, fontSize: 12 }}>{def.summary}</div>
                  <code style={{ color: theme.textMuted, fontSize: 11 }}>{def.key}</code>
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
                  <span
                    data-testid={`trade-quality-status-${def.key}`}
                    style={{ color: style.color, fontWeight: 600, fontSize: 13 }}
                  >
                    {style.label(st)}
                  </span>
                  {action && (
                    <Button
                      variant={st.kind === "on" ? "neutral" : "primary"}
                      disabled={!editable || mutation.pending}
                      title={editable ? undefined : "A shell export pins this setting; edit it there."}
                      onClick={() => {
                        setOutcome(null);
                        setPending({ key: def.key, value: action!.value });
                      }}
                      data-testid={`trade-quality-action-${def.key}`}
                    >
                      {action.label}
                    </Button>
                  )}
                </div>
              </div>
              {note && (
                <Notice
                  variant={note.kind === "paused" ? "warn" : "info"}
                  data-testid={`trade-quality-study-${note.kind}-${def.key}`}
                >
                  {note.text}
                </Notice>
              )}
              {def.key === RUNUP_KEY && (
                <div data-testid="trade-quality-s1-note" style={{ color: theme.textMuted, fontSize: 12 }}>
                  Study S1 of this rule was retired on 2026-11-27. Study S3, arm C, tests it now; see
                  Strategies → Rule Tests.
                </div>
              )}
              {def.key === ATR_KEY && (studiesUnavailable || (someStudyUnreadable && note == null)) && (
                <div data-testid="trade-quality-study-unavailable" style={{ color: theme.textMuted, fontSize: 12 }}>
                  Study status unavailable.
                </div>
              )}
              </div>
            );
          })}
        </div>
      )}

      {outcome && (
        <Notice variant={outcome.variant} data-testid="trade-quality-outcome">
          {outcome.text}
        </Notice>
      )}
      {mutation.error && (
        <Notice variant="warn" data-testid="trade-quality-write-error">
          {mutation.error}
        </Notice>
      )}

      <div style={{ fontSize: 12, color: theme.textSecondary }}>
        Other values: <Link to="/settings/feature-flags">Feature Flags</Link> (every control
        above). The calibrated measure&apos;s temperature, smoothing and sideways weight are in{" "}
        <Link to="/settings/tunables">Tunables → Regime Model</Link>.
      </div>

      {pending && (
        <DangerousConfirmDialog
          keys={[pending.key]}
          fields={fields}
          edited={{
            [pending.key]:
              typeof pending.value === "boolean" ? pending.value : String(pending.value),
          }}
          pending={mutation.pending}
          onCancel={() => setPending(null)}
          onConfirm={confirmWrite}
        />
      )}
    </div>
  );
}
