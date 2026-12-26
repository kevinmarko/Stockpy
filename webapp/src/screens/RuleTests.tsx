import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router";
import { api } from "../api/client";
import { RULE_STUDY_VERDICTS } from "../api/types";
import type {
  EntryDecisionsResponse,
  RuleStudiesResponse,
  RuleStudy,
  RuleStudyDetailResponse,
  RuleStudyGuardBlocked,
  RuleStudyPromotionRow,
  RuleStudyPromotionsResponse,
  RuleStudyQueueRow,
  RuleStudyRollbackResult,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { useAutoPoll } from "../hooks/useAutoPoll";
import { useMediaQuery } from "../hooks/useMediaQuery";
import { fmtDate, fmtDateTime } from "../format";
import { theme } from "../theme";
import { closeReasonLabel } from "../lib/closeReasons";
import { Modal } from "../components/Modal";
import { Toggle } from "../components/Toggle";
import { TabGuide } from "../components/TabGuide";
import { EntryDecisionPanel } from "../components/EntryDecisionPanel";
import { RuleStudyQueuePanel, queueReasonLabel, queueStateLabel } from "../components/RuleStudyQueuePanel";
import { SampleEtaTable, type SampleEtaLine } from "../components/SampleEtaTable";
import {
  CONTROLS_LINK,
  FrozenResults,
  Meter,
  PauseBanner,
  isReadable,
  numOrUnavailable,
  pctOrUnavailable,
  stateLabel,
  stateTip,
  unavailable,
  type ReadableStudy,
} from "../components/RuleStudiesPanel";
import { Button, ErrorState, InfoTip, Input, Loading, Notice, Table } from "../components/ui";
import { exitRuleText, fmtRuleValue } from "../ruleStudyRules";

/**
 * Rule Tests -- the pre-registered paper rule studies (docs/experiments/), one screen.
 *
 * Left: the studies (S1 entry-decision log, S2 ATR stop A/B/C, S3 entry rules A–G) with their
 * state. Right: the selected study's tabs (Overview, Arms, Entries, Pre-registration, Results).
 * Below: the queue (studies waiting for a slot, who holds the slots and why), then the control
 * room -- auto-adoption, adoption history with rollback, live control
 * settings, how the daily read runs, and an activity log.
 *
 * No peeking: before a study's frozen read this screen shows progress only (counts toward the
 * read point). It shows no per-arm return, difference or "leading" arm, and the Entries tab shows
 * leg counts per entry, never which arm closed. Missing numbers render "unavailable" with their
 * reason, never 0 (CONSTRAINT #4). Pre-registered parameters are read-only.
 */

const AUTO_ADOPT_KEY = "RULE_STUDY_AUTO_ADOPT_ENABLED";
const DAILY_JOB = "com.investyo.daily-rule-evidence";
const REPORT_CMD = "python scripts/rule_study_report.py";
const S1_ID = "s1";
const MONO = { fontFamily: "monospace" } as const;
/** "ADOPT, KEEP, UNDERPOWERED, SHADOW_INVALID or NOT_COMPARABLE", from the verdict type's own list. */
const VERDICT_LIST = `${RULE_STUDY_VERDICTS.slice(0, -1).join(", ")} or ${RULE_STUDY_VERDICTS[RULE_STUDY_VERDICTS.length - 1]}`;
const PANEL = {
  border: `1px solid ${theme.border}`,
  borderRadius: 8,
  padding: "var(--s-3)",
  background: theme.surface,
  minWidth: 0,
} as const;

type TabId = "overview" | "arms" | "entries" | "prereg" | "results";
const TABS: { id: TabId; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "arms", label: "Arms" },
  { id: "entries", label: "Entries" },
  { id: "prereg", label: "Pre-registration" },
  { id: "results", label: "Results" },
];

function shortName(s: RuleStudy): string {
  return s.title.split(":")[0]?.trim() || s.study_id;
}

function subName(s: RuleStudy): string {
  const rest = s.title.split(":").slice(1).join(":").trim();
  return rest || s.title;
}

function stateTone(state: string): string {
  if (state === "frozen") return theme.growth;
  if (state === "data_unavailable" || state === "frozen_unreadable") return theme.decline;
  if (state === "collecting") return theme.textSecondary;
  return theme.caution;
}

function Section({ title, tip, children, testId }: { title: string; tip?: string; children: ReactNode; testId?: string }) {
  return (
    <section style={PANEL} data-testid={testId}>
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", marginBottom: "var(--s-2)" }}>
        <h3 style={{ fontSize: "var(--t-body)", margin: 0, color: theme.textPrimary }}>{title}</h3>
        {tip && (
          <InfoTip triggerClassName="chip" content={tip}>
            ?
          </InfoTip>
        )}
      </div>
      {children}
    </section>
  );
}

function Locked({ children, testId }: { children: ReactNode; testId?: string }) {
  return (
    <div
      data-testid={testId}
      style={{
        border: `1px dashed ${theme.borderStrong}`,
        borderRadius: 6,
        padding: "var(--s-3)",
        color: theme.textMuted,
        fontSize: "var(--t-caption)",
        background: theme.surface2,
      }}
    >
      <span aria-hidden="true">🔒 </span>
      {children}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Screen
// ---------------------------------------------------------------------------

export function RuleTests() {
  const studies = useApi<RuleStudiesResponse>(() => api.getRuleStudies(), []);
  const entryLog = useApi<EntryDecisionsResponse>(() => api.getEntryDecisions(), []);
  const promotions = useApi<RuleStudyPromotionsResponse>(() => api.getRuleStudyPromotions(), []);
  // One poll refreshes everything on screen, so the rail, the open study's tabs, the S1 chip and the
  // control room never disagree. `pollTick` tells the open StudyPane to reload its own detail.
  const [pollTick, setPollTick] = useState(0);
  const { reload: reloadStudies } = studies;
  const { reload: reloadEntryLog } = entryLog;
  const { reload: reloadPromotions } = promotions;
  const [params, setParams] = useSearchParams();
  const list = studies.data?.studies ?? [];
  // A queued study (no card: it collects nothing yet) still opens, read-only, from the queue panel.
  const queueRows = studies.data?.queue ?? [];
  const requestedId = params.get("study");
  const knownRequest =
    requestedId != null &&
    (requestedId === S1_ID || list.some((s) => s.study_id === requestedId) || queueRows.some((r) => r.study_id === requestedId));
  // An id in the URL that matches no study (stale link): say so and fall back to the first study.
  const unknownId = requestedId != null && !knownRequest && list.length > 0 ? requestedId : null;
  const selectedId = knownRequest ? requestedId : (list[0]?.study_id ?? null);
  const tab = (TABS.find((t) => t.id === params.get("tab"))?.id ?? "overview") as TabId;

  // The S1 log feeds only the S1 rail chip and pane: it is fetched once on mount (so the chip renders)
  // and re-polled only while S1 is the open study.
  const s1Open = selectedId === S1_ID;
  const pollAll = useCallback(() => {
    reloadStudies();
    if (s1Open) reloadEntryLog();
    reloadPromotions();
    setPollTick((t) => t + 1);
  }, [reloadStudies, reloadEntryLog, reloadPromotions, s1Open]);
  useAutoPoll(pollAll, "observability", { hasError: studies.error != null });

  const select = (id: string) => {
    const next = new URLSearchParams(params);
    next.set("study", id);
    next.delete("tab");
    setParams(next, { replace: true });
  };
  // The queue panel sits below the detail: bring the opened study into view.
  const openFromQueue = (id: string) => {
    select(id);
    document.querySelector('[data-testid="rule-tests"]')?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  };
  const selectTab = (id: TabId) => {
    const next = new URLSearchParams(params);
    next.set("tab", id);
    setParams(next, { replace: true });
  };

  const selected = list.find((s) => s.study_id === selectedId) ?? null;
  const selectedQueued = selected == null ? (queueRows.find((r) => r.study_id === selectedId) ?? null) : null;
  // Rail beside the detail on wide screens; a horizontal row of studies above it otherwise.
  const wide = useMediaQuery("(min-width: 1100px)");

  return (
    <div data-testid="rule-tests" style={{ display: "flex", flexDirection: "column", gap: "var(--s-4)" }}>
      <header>
        <h2 style={{ fontSize: "var(--t-title)", margin: 0, color: theme.textPrimary }}>Rule tests</h2>
        <p style={{ margin: "var(--s-1) 0 0", color: theme.textSecondary, fontSize: "var(--t-caption)", maxWidth: "75ch" }}>
          Pre-registered paper tests of one trading rule each. Until a study&apos;s read is frozen you see progress only,
          never which arm is ahead: the studies were registered that way so nobody acts on noise.
        </p>
      </header>

      <TabGuide tabKey="rule-tests" />

      {studies.loading && !studies.data && <Loading lines={4} />}
      {!studies.loading && studies.error && (
        <ErrorState message={studies.error} status={studies.status} onRetry={studies.reload} />
      )}
      {!studies.error && studies.data?.error && (
        <Notice variant="warn" data-testid="rule-tests-error">
          {studies.data.error}
        </Notice>
      )}

      {!studies.error && studies.data && (
        <div style={{ display: "grid", gap: "var(--s-3)", gridTemplateColumns: wide ? "220px minmax(0, 1fr)" : "minmax(0, 1fr)", alignItems: "start" }}>
          <StudyRail
            studies={list}
            entryLog={entryLog.data}
            selectedId={selectedId}
            onSelect={select}
            horizontal={!wide}
          />
          <div style={{ minWidth: 0, display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
            {unknownId != null && (
              <Notice variant="warn" data-testid="rule-tests-unknown-study">
                Study {unknownId} not found. Showing {list[0] ? shortName(list[0]) : "the first study"} instead.
              </Notice>
            )}
            {selectedId === S1_ID ? (
              <S1Pane entryLog={entryLog} />
            ) : selected ? (
              <StudyPane key={selected.study_id} study={selected} tab={tab} onTab={selectTab} pollTick={pollTick} />
            ) : selectedQueued ? (
              <QueuedStudyPane key={selectedQueued.study_id} row={selectedQueued} />
            ) : (
              <div className="empty">No rule studies are registered.</div>
            )}
          </div>
        </div>
      )}

      {!studies.error && studies.data && <RuleStudyQueuePanel data={studies.data} onOpen={openFromQueue} />}

      <ControlRoom studies={list} promotions={promotions} />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Left rail
// ---------------------------------------------------------------------------

function StudyRail({
  studies,
  entryLog,
  selectedId,
  onSelect,
  horizontal,
}: {
  studies: RuleStudy[];
  entryLog: EntryDecisionsResponse | null;
  selectedId: string | null;
  onSelect: (id: string) => void;
  horizontal: boolean;
}) {
  const s1 = entryLog?.study ?? null;
  const s1Retired = entryLog?.registered_studies?.[S1_ID]?.retired_on != null;
  const s1Label = entryLog == null ? "loading" : s1 == null ? "unavailable" : s1Retired ? "Retired" : s1.gate_met ? "Gate met" : "Collecting";
  return (
    <nav
      aria-label="Rule studies"
      style={{
        display: horizontal ? "grid" : "flex",
        gridTemplateColumns: horizontal ? "repeat(auto-fit, minmax(min(100%, 180px), 1fr))" : undefined,
        flexDirection: "column",
        gap: "var(--s-2)",
        minWidth: 0,
      }}
      data-testid="rule-tests-rail"
    >
      {studies.map((s) => (
        <RailButton
          key={s.study_id}
          id={s.study_id}
          active={s.study_id === selectedId}
          onSelect={onSelect}
          name={shortName(s)}
          sub={subName(s)}
          chip={stateLabel(s.read_state)}
          chipColor={stateTone(s.read_state)}
          paused={!!s.paused}
        />
      ))}
      <RailButton
        id={S1_ID}
        active={selectedId === S1_ID}
        onSelect={onSelect}
        name="S1"
        sub="20-day run-up cap (entry-decision log)"
        chip={s1Label}
        chipColor={s1?.gate_met && !s1Retired ? theme.growth : theme.textSecondary}
        paused={false}
      />
    </nav>
  );
}

function RailButton({
  id,
  active,
  onSelect,
  name,
  sub,
  chip,
  chipColor,
  paused,
}: {
  id: string;
  active: boolean;
  onSelect: (id: string) => void;
  name: string;
  sub: string;
  chip: string;
  chipColor: string;
  paused: boolean;
}) {
  return (
    <button
      type="button"
      onClick={() => onSelect(id)}
      aria-current={active ? "true" : undefined}
      data-testid={`rule-tests-rail-${id}`}
      style={{
        textAlign: "left",
        border: `1px solid ${active ? theme.accent : theme.border}`,
        background: active ? theme.surface2 : theme.surface,
        borderRadius: 8,
        padding: "var(--s-2) var(--s-3)",
        color: theme.textPrimary,
        cursor: "pointer",
        display: "flex",
        flexDirection: "column",
        gap: 4,
      }}
    >
      <span style={{ fontWeight: 600 }}>{name}</span>
      <span style={{ fontSize: "var(--t-caption)", color: theme.textSecondary }}>{sub}</span>
      <span style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
        <span style={{ fontSize: "var(--t-micro)", fontWeight: 600, padding: "2px 8px", borderRadius: "var(--r-pill)", border: `1px solid ${chipColor}`, color: chipColor }}>
          {chip}
        </span>
        {paused && (
          <span style={{ fontSize: "var(--t-micro)", fontWeight: 600, padding: "2px 8px", borderRadius: "var(--r-pill)", border: `1px solid ${theme.caution}`, color: theme.caution }}>
            Paused
          </span>
        )}
      </span>
    </button>
  );
}

// ---------------------------------------------------------------------------
// S1 (entry-decision log) pane
// ---------------------------------------------------------------------------

function S1Pane({ entryLog }: { entryLog: ReturnType<typeof useApi<EntryDecisionsResponse>> }) {
  const retired = entryLog.currentData?.registered_studies?.[S1_ID]?.retired_on != null;
  return (
    <div data-testid="rule-tests-s1" style={{ minWidth: 0 }}>
      <p style={{ fontSize: "var(--t-caption)", color: theme.textSecondary, marginTop: 0 }}>
        S1 is a log study: it compares the BUY candidates the run-up cap would skip with the ones it would take, using
        stored forward returns. It costs no capital and has no arms.{" "}
        {retired ? "It is retired: no comparison will be read." : "Its comparison stays withheld until its gate is met."}
      </p>
      {!retired && <S1SampleEta eta={entryLog.currentData?.study?.sample_eta ?? null} />}
      <EntryDecisionPanel prefetched={entryLog} />
    </div>
  );
}

function S1SampleEta({ eta }: { eta: NonNullable<EntryDecisionsResponse["study"]>["sample_eta"] | null }) {
  if (eta == null) return null;
  const g = eta.groups;
  const lines: SampleEtaLine[] = [
    { key: "skipped", label: "Skipped by the cap", row: g.skipped, dates: { n: g.skipped.dates_n, planned: g.skipped.dates_planned } },
    { key: "taken", label: "Taken (control)", row: g.taken, dates: { n: g.taken.dates_n, planned: g.taken.dates_planned } },
  ];
  return (
    <div style={{ marginBottom: "var(--s-3)" }}>
      <SampleEtaTable
        lines={lines}
        unit={eta.unit}
        plannedField={eta.planned_n_field}
        windowDays={eta.window_days}
        minEntries={eta.min_entries}
        note={eta.note}
        extraNote={`Both floors must be met (rows and distinct dates); ${eta.lag_note}`}
        testId="rule-tests-eta-s1"
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Study pane (S2, S3)
// ---------------------------------------------------------------------------

/**
 * What the re-base did to the control, derived from the arm definitions only (never per-arm outcomes).
 * Null when the defs are not loaded or the study is not an entry study.
 */
function controlDescription(study: RuleStudy, detail: RuleStudyDetailResponse | null): string | null {
  if (study.kind !== "entry" || detail == null) return null;
  const control = detail.arms.find((a) => a.is_control);
  if (!control) return null;
  const r = control.entry_rules;
  const noCaps = r != null && r.max_new_entries_per_day == null && r.max_positions_per_sector == null && r.max_runup_20d == null;
  if (noCaps) return `Arm ${control.arm} is now the no-caps control; each other arm changes one rule (see the arm table).`;
  return `Arm ${control.arm} is the control; each other arm changes one rule (see the arm table).`;
}

/**
 * Banner for a re-based study (S3 amendment 8). Once the detail payload has loaded it is
 * authoritative (an explicit null `rebased_at` = not re-based); the list's `preregistered`
 * copy is only a fallback while the detail is still loading.
 */
function RebaseBanner({ study: s, detail, loading }: { study: RuleStudy; detail: RuleStudyDetailResponse | null; loading: boolean }) {
  const rebasedAt = detail ? (detail.rebased_at ?? null) : (s.preregistered?.rebased_at ?? null);
  if (!rebasedAt) return null;
  const startsAt = detail ? (detail.starts_at ?? rebasedAt) : (s.preregistered?.starts_at ?? rebasedAt);
  const excluded = detail?.excluded_before_start;
  const control = controlDescription(s, detail);
  return (
    <Notice variant="info" data-testid={`rule-tests-rebase-${s.study_id}`}>
      Re-based {fmtDateTime(rebasedAt)}.{" "}
      {control ?? "The study was re-based."} Legs entered before {fmtDateTime(startsAt)} ran under the old definitions and are excluded from the read.{" "}
      <span data-testid={`rule-tests-rebase-excluded-${s.study_id}`}>
        {detail == null
          ? loading ? "loading…" : "excluded count unavailable"
          : excluded == null ? "excluded count unavailable" : `${excluded} ${excluded === 1 ? "leg" : "legs"} excluded (pre-re-base)`}
      </span>
    </Notice>
  );
}

function StudyPane({
  study: s,
  tab,
  onTab,
  pollTick,
}: {
  study: RuleStudy;
  tab: TabId;
  onTab: (t: TabId) => void;
  pollTick: number;
}) {
  const detail = useApi<RuleStudyDetailResponse>(() => api.getRuleStudyDetail(s.study_id), [s.study_id]);
  // The parent's poll bumps `pollTick`; reload (not a deps change, which would clear `currentData` and
  // blank the tabs) so the detail stays mounted while it refetches.
  const { reload: reloadDetail } = detail;
  const lastTick = useRef(pollTick);
  useEffect(() => {
    if (lastTick.current === pollTick) return;
    lastTick.current = pollTick;
    reloadDetail();
  }, [pollTick, reloadDetail]);
  const d = detail.currentData;
  return (
    <div style={{ ...PANEL, display: "flex", flexDirection: "column", gap: "var(--s-3)" }} data-testid={`rule-tests-pane-${s.study_id}`}>
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap" }}>
        <h3 style={{ margin: 0, fontSize: "var(--t-body)", color: theme.textPrimary }}>{s.title}</h3>
        <InfoTip triggerClassName="chip" content={stateTip(s.read_state)}>
          <span data-testid={`rule-tests-state-${s.study_id}`}>{stateLabel(s.read_state)}</span>
        </InfoTip>
        {s.paused && <span className="chip">Paused</span>}
      </div>
      <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>
        {s.preregistered ? <>Started {s.preregistered.start_date} · </> : null}
        {s.kind === "exit"
          ? "Exit rule, shadow ledger"
          : s.kind === "entry"
            ? "Entry rules, shadow ledger + paper sleeves"
            : s.kind === "deferral"
              ? "Extended-hours entries deferred to the open, shadow ledger (report-only)"
              : s.kind === "sizing"
                ? "Position sizing (live Kelly weight vs the flat probe weight), shadow ledger"
                : s.kind === "exit_rules"
                  ? "Exit rules (the live exits vs a trailing stop and a time stop added to them), shadow ledger"
                  : s.kind}
        {" · "}
        <span style={MONO}>{s.doc_path}</span>
      </div>

      <RebaseBanner study={s} detail={d ?? null} loading={detail.loading} />

      <div role="tablist" aria-label={`${shortName(s)} views`} style={{ display: "flex", gap: 4, flexWrap: "wrap", borderBottom: `1px solid ${theme.border}` }}>
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            aria-selected={t.id === tab}
            data-testid={`rule-tests-tab-${t.id}`}
            onClick={() => onTab(t.id)}
            style={{
              border: "none",
              background: "none",
              padding: "var(--s-2) var(--s-3)",
              cursor: "pointer",
              color: t.id === tab ? theme.textPrimary : theme.textSecondary,
              fontWeight: t.id === tab ? 600 : 400,
              borderBottom: `2px solid ${t.id === tab ? theme.accent : "transparent"}`,
              marginBottom: -1,
            }}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div role="tabpanel" style={{ minWidth: 0 }}>
        {!isReadable(s) ? (
          <Notice variant="warn" data-testid={`rule-tests-unreadable-${s.study_id}`}>
            {unavailable(s.read_state_detail ?? "study could not be read")}. No progress or results shown.
          </Notice>
        ) : tab === "overview" ? (
          <OverviewTab study={s} detail={d} />
        ) : tab === "arms" ? (
          <DetailGate detail={detail}>{(dd) => <ArmsTab kind={s.kind} studyId={s.study_id} detail={dd} />}</DetailGate>
        ) : tab === "entries" ? (
          <DetailGate detail={detail}>{(dd) => <EntriesTab detail={dd} />}</DetailGate>
        ) : tab === "prereg" ? (
          <PreregTab study={s} detail={d} detailError={detail.error} />
        ) : (
          <ResultsTab study={s} />
        )}
      </div>
    </div>
  );
}

/**
 * A registered queue entry with no card (queued, due, or an unusable activation record): what the
 * detail endpoint says about it -- why it is not collecting, its queue reasons and its registered
 * arms. It has no legs, so no entries, progress or results exist to show (never an empty ledger).
 */
function QueuedStudyPane({ row }: { row: RuleStudyQueueRow }) {
  const detail = useApi<RuleStudyDetailResponse>(() => api.getRuleStudyDetail(row.study_id), [row.study_id]);
  const d = detail.currentData;
  // State and reasons from the same queue payload the panel below shows, so the two never disagree.
  const reasons = row.reasons?.length ? row.reasons : (d?.queue_entry?.reasons ?? []);
  const state = row.state;
  return (
    <div style={{ ...PANEL, display: "flex", flexDirection: "column", gap: "var(--s-3)" }} data-testid={`rule-tests-queued-${row.study_id}`}>
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap" }}>
        <h3 style={{ margin: 0, fontSize: "var(--t-body)", color: theme.textPrimary }}>{d?.title ?? row.title}</h3>
        <span className="chip" data-testid={`rule-tests-queued-state-${row.study_id}`}>
          Not collecting · {queueStateLabel(state)}
        </span>
      </div>
      <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>
        Queue position {row.position} · <span style={MONO}>{row.doc_path}</span>
      </div>
      <DetailGate detail={detail}>
        {(dd) => (
          <>
            <Notice variant="info" data-testid={`rule-tests-not-collecting-${row.study_id}`}>
              {dd.not_collecting_reason ?? "This study is not collecting yet."} Entries, progress and results appear
              here once it collects; nothing on this screen starts it.
            </Notice>
            {reasons.length > 0 && (
              <ul style={{ margin: 0, paddingLeft: "var(--s-4)", fontSize: "var(--t-caption)", color: theme.textSecondary }}>
                {reasons.map((c) => (
                  <li key={c} data-testid={`rule-tests-queued-reason-${row.study_id}`}>
                    {queueReasonLabel(c)}
                  </li>
                ))}
              </ul>
            )}
            <h4 style={{ fontSize: "var(--t-caption)", textTransform: "uppercase", letterSpacing: "0.05em", color: theme.textSecondary, margin: 0 }}>
              Arms (pre-registered)
            </h4>
            <ArmsTab kind={dd.kind ?? "unknown"} studyId={row.study_id} detail={dd} />
          </>
        )}
      </DetailGate>
    </div>
  );
}

function DetailGate({
  detail,
  children,
}: {
  detail: ReturnType<typeof useApi<RuleStudyDetailResponse>>;
  children: (d: RuleStudyDetailResponse) => ReactNode;
}) {
  if (detail.loading && !detail.currentData) return <Loading lines={3} />;
  if (detail.error) return <ErrorState message={detail.error} status={detail.status} onRetry={detail.reload} />;
  if (!detail.currentData) return null;
  return (
    <>
      {detail.currentData.error && (
        <Notice variant="warn" style={{ marginBottom: "var(--s-2)" }}>
          {detail.currentData.error}
        </Notice>
      )}
      {children(detail.currentData)}
    </>
  );
}

// ---- Overview ---------------------------------------------------------------

function OverviewTab({ study: s, detail }: { study: ReadableStudy; detail: RuleStudyDetailResponse | null }) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)" }}>
      {s.paused && <PauseBanner study={s} />}
      <ReadPointChecklist study={s} />
      <StudySampleEta study={s} />
      <ArmTable study={s} detail={detail} />
    </div>
  );
}

/** Per-arm n, planned n and projected date from the backend's `sample_eta` (counts only). */
function StudySampleEta({ study: s }: { study: ReadableStudy }) {
  const eta = s.sample_eta;
  if (eta == null || eta.study == null) return null;
  const studyLabel = s.kind === "entry" ? "Study (observed sessions)" : "Study";
  const lines: SampleEtaLine[] = [
    { key: "study", label: studyLabel, row: eta.study },
    ...Object.keys(eta.arms)
      .sort()
      .map((arm) => ({
        key: arm,
        // An entry study's arm row counts legs entered, not the study's sessions.
        label: `${arm}${arm === s.preregistered.control_arm ? " (control)" : ""}${s.kind === "entry" ? ", legs entered" : ""}`,
        row: eta.arms[arm],
      })),
  ];
  return (
    <SampleEtaTable
      lines={lines}
      unit={eta.unit}
      plannedField={eta.planned_n_field}
      windowDays={eta.window_days}
      minEntries={eta.min_entries}
      note={eta.note}
      extraNote={s.kind === "entry" ? "An arm's legs are shown, but every arm reads at the study's planned sessions" : undefined}
      testId={`rule-tests-eta-${s.study_id}`}
    />
  );
}

export type PaceEstimate =
  | { kind: "weeks"; weeks: number; capped: boolean; hardStopWeeks: number; unit: string }
  | { kind: "reached"; unit: string }
  | { kind: "unavailable"; reason: string };

const finiteNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

/**
 * Weeks until the planned sample is collected, at the pace so far (done / weeks elapsed), capped by the
 * hard stop. Counts only the planned entries (exit studies) or planned sessions (entry studies); the
 * divergence requirements are not modelled. Any missing or zero input returns an unavailable reason,
 * never a guessed number (CONSTRAINT #4).
 */
const WEEK_MS = 7 * 24 * 60 * 60 * 1000;

export function estimatePace(study: ReadableStudy, nowMs: number = Date.now()): PaceEstimate {
  const p = study.preregistered;
  const pr = study.progress;
  const isEntry = study.kind === "entry";
  const unit = isEntry ? "sessions" : "entries";
  const done = isEntry ? pr.sessions : pr.entries;
  const planned = isEntry ? p.planned_days : p.planned_entries;
  // weeks_elapsed runs from the registry start_date (it is what the hard stop counts), but a re-based
  // study counts only legs after the re-base instant, so its pace is measured from rebased_at instead.
  let elapsed = pr.weeks_elapsed;
  if (p.rebased_at != null) {
    const rebasedMs = Date.parse(p.rebased_at);
    if (!Number.isFinite(rebasedMs)) return { kind: "unavailable", reason: "re-base time unreadable" };
    elapsed = (nowMs - rebasedMs) / WEEK_MS;
  }
  const sinceStart = pr.weeks_elapsed;
  const hardStop = p.hard_stop_weeks;
  if (!finiteNum(done)) return { kind: "unavailable", reason: `${unit} observed not reported` };
  if (!finiteNum(planned) || planned <= 0) return { kind: "unavailable", reason: `planned ${unit} not registered` };
  if (!finiteNum(hardStop) || hardStop <= 0) return { kind: "unavailable", reason: "hard stop not registered" };
  if (done >= planned) return { kind: "reached", unit };
  if (!finiteNum(elapsed) || elapsed <= 0) return { kind: "unavailable", reason: "no elapsed time yet, so no pace to measure" };
  if (done <= 0) return { kind: "unavailable", reason: `no ${unit} yet, so no pace to measure` };
  if (!finiteNum(sinceStart)) return { kind: "unavailable", reason: "weeks since the study start not reported" };
  const remainingAtPace = (planned / (done / elapsed)) - elapsed;
  const remainingToStop = Math.max(0, hardStop - sinceStart);
  const capped = remainingAtPace > remainingToStop;
  const weeks = Math.ceil(capped ? remainingToStop : remainingAtPace);
  return { kind: "weeks", weeks, capped, hardStopWeeks: hardStop, unit };
}

function paceText(e: PaceEstimate): string {
  if (e.kind === "unavailable") return `Pace unavailable: ${e.reason}.`;
  if (e.kind === "reached") return `Planned ${e.unit} already reached.`;
  const w = `${e.weeks} ${e.weeks === 1 ? "week" : "weeks"}`;
  return e.capped
    ? `About ${w} to the read point at the current pace (planned ${e.unit} only), capped by the hard stop at ${e.hardStopWeeks} weeks.`
    : `About ${w} to the read point at the current pace (planned ${e.unit} only; hard stop at ${e.hardStopWeeks} weeks).`;
}

function ReadPointChecklist({ study: s }: { study: ReadableStudy }) {
  const p = s.preregistered;
  const pr = s.progress;
  const reason = s.read_state === "data_unavailable" && s.read_state_detail ? s.read_state_detail : "progress unreadable";
  const treatment = Object.keys(p.arms).filter((a) => a !== p.control_arm);
  const sa = pr.shadow_agreement;
  const isEntry = s.kind === "entry";
  const isDeferral = s.kind === "deferral";
  const isSizing = s.kind === "sizing";
  const isExitRules = s.kind === "exit_rules";
  return (
    <div data-testid={`rule-tests-checklist-${s.study_id}`}>
      <h4 style={{ fontSize: "var(--t-caption)", textTransform: "uppercase", letterSpacing: "0.05em", color: theme.textSecondary, margin: "0 0 var(--s-2)" }}>
        What the read still needs
      </h4>
      {isEntry ? (
        <>
          <Meter
            label="Sessions observed"
            value={pr.sessions ?? null}
            max={p.planned_days ?? null}
            text={`${pr.sessions} of ${p.planned_days} planned`}
            reason={reason}
          />
          {treatment.map((arm) => {
            const v = pr.divergent_weeks_per_arm?.[arm];
            return (
              <Meter
                key={arm}
                label={`Divergent weeks, arm ${arm}`}
                value={v ?? null}
                max={p.min_divergent_weeks ?? null}
                text={`${v} of ${p.min_divergent_weeks} needed`}
                reason={reason}
              />
            );
          })}
        </>
      ) : isDeferral ? (
        <>
          <Meter
            label="Extended-hours entries"
            value={pr.entries}
            max={p.planned_entries ?? null}
            text={`${pr.entries} of ${p.planned_entries} planned`}
            reason={reason}
          />
          <div style={{ fontSize: "var(--t-caption)", color: theme.textSecondary, marginBottom: "var(--s-2)" }} data-testid={`rule-tests-pending-b-${s.study_id}`}>
            Pending B deferrals (waiting for their regular-session open):{" "}
            <span style={MONO}>{pr.pending_b == null ? unavailable(reason) : String(pr.pending_b)}</span>
          </div>
        </>
      ) : (
        <>
          <Meter label="Entries" value={pr.entries} max={p.planned_entries ?? null} text={`${pr.entries} of ${p.planned_entries} planned`} reason={reason} />
          {treatment.map((arm) => {
            const v = pr.divergent_pairs_in_cohort?.[arm];
            return (
              <Meter
                key={arm}
                label={
                  isSizing
                    ? `Divergent entries, arm ${arm} (the two weights differ)`
                    : isExitRules
                      ? `Divergent pairs, arm ${arm} (${exitRuleText(p.exit_profiles?.[arm])})`
                      : `Divergent pairs, arm ${arm} (${p.arms[arm]}×)`
                }
                value={v ?? null}
                max={p.min_divergent ?? null}
                text={`${v} of ${p.min_divergent} needed`}
                reason={reason}
              />
            );
          })}
        </>
      )}
      {sa == null || sa.rate == null ? (
        <Meter
          label="A-shadow agreement"
          value={null}
          max={null}
          text=""
          reason={
            sa == null
              ? (isDeferral || isSizing) && pr.legs_per_arm != null
                ? "measured at the read point (not part of this study's progress)"
                : reason
              : sa.reason ?? "no rate yet"
          }
          testId={`rule-tests-agreement-${s.study_id}`}
        />
      ) : (
        <Meter
          label="A-shadow agreement"
          value={sa.rate}
          max={1}
          text={`${pctOrUnavailable(sa.rate, 1)}, needs ${pctOrUnavailable(sa.threshold, 0)}`}
          testId={`rule-tests-agreement-${s.study_id}`}
        />
      )}
      <Meter
        label="Weeks elapsed"
        value={pr.weeks_elapsed}
        max={p.hard_stop_weeks}
        text={`${pr.weeks_elapsed} of ${p.hard_stop_weeks} (hard stop)`}
        reason={reason}
      />
      {!pr.read_point && s.sample_eta?.study == null && (
        <div style={{ fontSize: "var(--t-caption)", color: theme.textSecondary }} data-testid={`rule-tests-pace-${s.study_id}`}>
          {paceText(estimatePace(s))}
        </div>
      )}
      <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>
        {pr.read_point ? "Read point reached." : "Read point not reached."}
        {pr.read_point_reason ? ` ${pr.read_point_reason}.` : ""}
        {s.read_state_detail ? ` ${s.read_state_detail}` : ""}
      </div>
    </div>
  );
}

/** Control-arm label from its own entry rules (all three caps null = no caps); unknown rules are not guessed. */
function controlRuleLabel(r: RuleStudyDetailResponse["arms"][number]["entry_rules"] | undefined): string {
  if (r == null) return "see Arms tab";
  const noCaps = r.max_new_entries_per_day == null && r.max_positions_per_sector == null && r.max_runup_20d == null;
  return noCaps ? "no-caps control" : "live entry rules";
}

function ArmTable({ study: s, detail }: { study: ReadableStudy; detail: RuleStudyDetailResponse | null }) {
  const p = s.preregistered;
  const pr = s.progress;
  const arms = Object.keys(p.arms).sort();
  const defs = new Map((detail?.arms ?? []).map((a) => [a.arm, a]));
  const frozen = s.read_state === "frozen";
  const results = s.frozen_read?.results ?? null;
  const isEntry = s.kind === "entry";
  const isDeferral = s.kind === "deferral";
  const isSizing = s.kind === "sizing";
  const isExitRules = s.kind === "exit_rules";
  // F3 disclosure: an exit study's progress carries the key (null when the legs are unreadable).
  const showGuard = !isEntry && pr.guard_blocked_per_arm !== undefined;
  const reason = s.read_state === "data_unavailable" && s.read_state_detail ? s.read_state_detail : "progress unreadable";
  const cell = (v: number | null | undefined) => (v == null ? unavailable(pr.legs_per_arm == null ? reason : null) : String(v));
  return (
    <div style={{ overflowX: "auto" }}>
      <Table style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid={`rule-tests-arms-${s.study_id}`}>
        <thead>
          <tr>
            <th style={{ textAlign: "left" }}>Arm</th>
            <th style={{ textAlign: "left" }}>Rule</th>
            <th className="num">Open</th>
            <th className="num">Closed</th>
            <th className="num">Lost</th>
            <th className="num">{isEntry ? "Divergent weeks" : isSizing ? "Divergent entries" : "Divergent pairs"}</th>
            <th className="num">Lost share</th>
            {showGuard && (
              <th className="num" title={GUARD_TITLE}>
                Guard-blocked
              </th>
            )}
            <th style={{ textAlign: "left" }}>Result</th>
          </tr>
        </thead>
        <tbody>
          {arms.map((arm) => {
            const legs = pr.legs_per_arm?.[arm];
            const def = defs.get(arm);
            const isControl = arm === p.control_arm;
            const div = isControl
              ? "control"
              : isDeferral
                ? "n/a (paired per entry)"
                : isEntry
                  ? cell(pr.divergent_weeks_per_arm?.[arm])
                  : cell(pr.divergent_pairs_in_cohort?.[arm]);
            const share = pr.row_lost_share?.[arm];
            const verdict = results?.[arm]?.verdict ?? null;
            return (
              <tr key={arm} data-testid={`rule-tests-arm-${s.study_id}-${arm}`}>
                <td style={{ fontWeight: 600 }}>
                  {arm}
                  {isControl ? " (control)" : ""}
                </td>
                <td style={{ color: theme.textSecondary }}>
                  {isEntry
                    ? (def?.differs_by ?? (isControl ? controlRuleLabel(def?.entry_rules) : "see Arms tab"))
                    : isDeferral
                      ? isControl
                        ? "the real extended-hours fill"
                        : "deferred to the first regular-session cycle"
                      : isSizing
                        ? isControl
                          ? "the live weight (Kelly where positive, else the probe)"
                          : "the flat probe weight, as live applies it"
                        : isExitRules
                          ? `signal exit, ${exitRuleText(p.exit_profiles?.[arm])} at ${p.arms[arm]}× ATR`
                          : `${p.arms[arm]}× ATR stop`}
                </td>
                <td className="num">{cell(legs?.open)}</td>
                <td className="num">{cell(legs?.closed)}</td>
                <td className="num">{cell(legs?.row_lost)}</td>
                <td className="num">{div}</td>
                <td className="num" title={isDeferral || isSizing ? "shown with the read" : share == null ? "no legs yet, so unmeasured" : undefined}>
                  {isDeferral || isSizing ? "at read point" : share == null ? "unavailable" : pctOrUnavailable(share, 1)}
                </td>
                {showGuard && (
                  <td className="num" data-testid={`rule-tests-guard-${s.study_id}-${arm}`}>
                    {guardCell(pr.guard_blocked_per_arm, arm, isControl, reason)}
                  </td>
                )}
                <td>
                  {isControl ? (
                    <span style={{ color: theme.textMuted }}>baseline</span>
                  ) : frozen ? (
                    <span style={{ fontWeight: 600 }}>{verdict ?? "unavailable"}</span>
                  ) : (
                    <span style={{ color: theme.textMuted }} data-testid={`rule-tests-locked-${s.study_id}-${arm}`}>
                      🔒 at read point
                    </span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </Table>
      {showGuard && (
        <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted, marginTop: "var(--s-1)" }}>
          Guard-blocked: legs whose ATR stop the bad-price guard held because the price was below half the entry
          price. They are not stop hits and are not dropped: they stay in the comparison with their real later
          outcome, as the live position does. Shown as legs (cohort pairs touched) for each treatment arm.
        </div>
      )}
    </div>
  );
}

const GUARD_TITLE =
  "Legs whose ATR stop the >50% bad-price guard blocked at least once. Disclosure only: they stay in the read with their real outcome.";

/** "legs" for the control, "legs (cohort pairs)" for a treatment arm; unavailable (never 0) when unreadable. */
function guardCell(
  g: Record<string, RuleStudyGuardBlocked> | null | undefined,
  arm: string,
  isControl: boolean,
  reason: string,
): string {
  if (g == null) return unavailable(reason);
  const row = g[arm];
  if (row == null) return unavailable("not reported for this arm");
  return isControl || row.cohort_pairs == null ? String(row.legs) : `${row.legs} (${row.cohort_pairs})`;
}

// ---- Arms -------------------------------------------------------------------

function fmtCap(v: number | null | undefined): string {
  return v == null ? "off" : String(v);
}

/** The column an arm's own value goes in, per study kind. S4/S6 arms share one live exit rule, so
 *  their value is what the registry's `arm_labels` say the arm does, never an ATR multiple. */
const ARM_VALUE_HEADER: Record<string, string> = { exit: "ATR stop", deferral: "Entry", sizing: "Weight", exit_rules: "Exit rule" };

function armValue(kind: string, a: RuleStudyDetailResponse["arms"][number]): string {
  if (kind === "exit") return a.atr_stop_multiple == null ? "unavailable" : `${a.atr_stop_multiple}×`;
  if (a.label) return a.label;
  if (kind === "deferral" || kind === "sizing" || kind === "exit_rules") return unavailable("no arm label in the registry");
  return a.atr_stop_multiple == null ? "unavailable" : `${a.atr_stop_multiple}× ATR stop`;
}

/**
 * The arm definitions (registry, read-only). Exit studies (S2) show each arm's ATR multiple, entry
 * studies (S3) their entry rules, deferral (S4) and sizing (S6) studies what each arm does in words
 * (`label`). Used by an active study's pane and by a queued study's pane alike.
 */
/** An exit-rules (S5) arm's multiple: k_act once active; before activation, what it will be (never a fixed value). */
function armMultiple(a: RuleStudyDetailResponse["arms"][number]): string {
  if (a.atr_stop_multiple != null) return `${a.atr_stop_multiple}×`;
  return a.multiple_note ?? "unavailable";
}

export function ArmsTab({ kind, studyId, detail }: { kind: string; studyId: string; detail: RuleStudyDetailResponse }) {
  const isEntry = kind === "entry";
  const isExitRules = kind === "exit_rules";
  if (detail.arms.length === 0) {
    return (
      <div className="empty" data-testid={`rule-tests-armdefs-empty-${studyId}`}>
        No arm definitions were returned{detail.arms_unavailable_reason ? ` (${detail.arms_unavailable_reason})` : ""}.
      </div>
    );
  }
  return (
    <div style={{ overflowX: "auto" }}>
      <Table style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid={`rule-tests-armdefs-${studyId}`}>
        <thead>
          <tr>
            <th style={{ textAlign: "left" }}>Arm</th>
            {isEntry ? (
              <>
                <th className="num">Daily cap</th>
                <th className="num">Sector cap</th>
                <th className="num">Run-up cap</th>
                <th className="num">Regime floor</th>
                <th style={{ textAlign: "left" }}>Regime veto</th>
                <th className="num">Earnings blackout</th>
              </>
            ) : (
              <th className={kind === "exit" ? "num" : undefined} style={kind === "exit" ? undefined : { textAlign: "left" }}>
                {ARM_VALUE_HEADER[kind] ?? "Arm rule"}
              </th>
            )}
            {isExitRules && <th style={{ textAlign: "left" }}>ATR stop multiple</th>}
            <th style={{ textAlign: "left" }}>The one difference</th>
          </tr>
        </thead>
        <tbody>
          {detail.arms.map((a) => (
            <tr key={a.arm} data-testid={`rule-tests-armdef-${studyId}-${a.arm}`}>
              <td style={{ fontWeight: 600 }}>{a.arm}</td>
              {isEntry ? (
                <>
                  <td className="num">{fmtCap(a.entry_rules?.max_new_entries_per_day)}</td>
                  <td className="num">{fmtCap(a.entry_rules?.max_positions_per_sector)}</td>
                  <td className="num">{fmtCap(a.entry_rules?.max_runup_20d)}</td>
                  <td className="num">{numOrUnavailable(a.entry_rules?.regime_size_floor ?? null)}</td>
                  <td>{a.entry_rules == null ? "unavailable" : a.entry_rules.regime_veto ? "yes" : "no"}</td>
                  <td className="num">
                    {a.entry_rules == null
                      ? "unavailable"
                      : a.entry_rules.earnings_blackout_days
                        ? `${a.entry_rules.earnings_blackout_days} days`
                        : "off"}
                  </td>
                </>
              ) : (
                <td className={kind === "exit" ? "num" : undefined} data-testid={`rule-tests-armvalue-${studyId}-${a.arm}`}>
                  {armValue(kind, a)}
                </td>
              )}
              {isExitRules && <td data-testid={`rule-tests-armmultiple-${studyId}-${a.arm}`}>{armMultiple(a)}</td>}
              <td style={{ color: theme.textSecondary }}>{a.is_control
                  ? isEntry
                    ? (controlRuleLabel(a.entry_rules) === "no-caps control" ? "no-caps control" : `control: ${controlRuleLabel(a.entry_rules)}`)
                    : "control: the live rule"
                  : a.differs_by ?? "unavailable"}</td>
            </tr>
          ))}
        </tbody>
      </Table>
      <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>
        Arm values are pre-registered and read-only. Changing one is a docs and code change.
        {kind === "deferral" || kind === "sizing"
          ? " Both arms exit on the same live rule (signal exit, then the live ATR stop)."
          : isExitRules
            ? " Every arm keeps the signal exit and shares one ATR stop multiple, the live value in force at activation; each treatment arm adds one exit rule."
            : ""}
      </p>
    </div>
  );
}

// ---- Entries ----------------------------------------------------------------

const ENTRIES_PAGE = 50;

/** Newest entry first; an entry with no readable time sorts last (never given a made-up time). */
export function newestFirst<T extends { entry_ts: string | null }>(rows: readonly T[]): T[] {
  const t = (r: T) => (r.entry_ts == null ? NaN : Date.parse(r.entry_ts));
  return [...rows].sort((a, b) => {
    const ta = t(a);
    const tb = t(b);
    if (Number.isNaN(ta) && Number.isNaN(tb)) return 0;
    if (Number.isNaN(ta)) return 1;
    if (Number.isNaN(tb)) return -1;
    return tb - ta;
  });
}

function EntriesTab({ detail }: { detail: RuleStudyDetailResponse }) {
  const [shown, setShown] = useState(ENTRIES_PAGE);
  const sorted = useMemo(() => newestFirst(detail.entries ?? []), [detail.entries]);
  if (detail.entries == null) {
    return (
      <Notice variant="warn" data-testid="rule-tests-entries-error">
        {unavailable(detail.entries_error ?? "entries unreadable")}
      </Notice>
    );
  }
  if (detail.entries.length === 0) return <div className="empty">No entries yet: no arm has opened a leg.</div>;
  const visible = detail.per_arm_outcomes_visible;
  const arms = detail.arms.map((a) => a.arm);
  // Before the read a deferral study (S4) withholds which arms have a leg and the leg counts too
  // (`withheld_fields`): those columns are not drawn at all rather than shown as empty.
  const withheld = new Set(visible ? [] : (detail.withheld_fields ?? []));
  const showArms = !withheld.has("arms_with_leg");
  const showCounts = !visible && !withheld.has("counts");
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
      {!visible && detail.withheld_reason && (
        <Notice variant="info" data-testid="rule-tests-entries-withheld">
          {detail.withheld_reason}
        </Notice>
      )}
      <div style={{ overflowX: "auto" }}>
        <Table style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid="rule-tests-entries">
          <thead>
            <tr>
              <th style={{ textAlign: "left" }}>Symbol</th>
              <th style={{ textAlign: "left" }}>Entered</th>
              {showArms && <th style={{ textAlign: "left" }}>Arms with a leg</th>}
              {visible ? (
                arms.map((a) => (
                  <th key={a} style={{ textAlign: "left" }}>
                    {a}
                  </th>
                ))
              ) : showCounts ? (
                <>
                  <th className="num">Open</th>
                  <th className="num">Closed</th>
                  <th className="num">Lost</th>
                </>
              ) : null}
            </tr>
          </thead>
          <tbody>
            {sorted.slice(0, shown).map((e) => (
              <tr key={`${e.symbol}-${e.entry_ts ?? "na"}`}>
                <td style={{ fontWeight: 600 }}>{e.symbol}</td>
                <td>{e.entry_ts == null ? "unavailable" : fmtDateTime(e.entry_ts)}</td>
                {showArms && <td style={MONO}>{e.arms_with_leg == null ? "withheld" : e.arms_with_leg.join(" ") || "none"}</td>}
                {visible ? (
                  arms.map((a) => {
                    const leg = e.per_arm?.[a];
                    return (
                      <td key={a}>
                        {leg == null ? "—" : leg.status}
                        {leg?.close_reason ? <span style={{ color: theme.textMuted }} title={leg.close_reason}> ({closeReasonLabel(leg.close_reason)})</span> : null}
                      </td>
                    );
                  })
                ) : showCounts ? (
                  <>
                    <td className="num">{e.counts == null ? "withheld" : e.counts.open}</td>
                    <td className="num">{e.counts == null ? "withheld" : e.counts.closed}</td>
                    <td className="num">{e.counts == null ? "withheld" : e.counts.row_lost}</td>
                  </>
                ) : null}
              </tr>
            ))}
          </tbody>
        </Table>
      </div>
      <div style={{ display: "flex", alignItems: "center", gap: "var(--s-2)", flexWrap: "wrap", fontSize: "var(--t-caption)", color: theme.textMuted }}>
        <span data-testid="rule-tests-entries-count">
          Showing {Math.min(shown, sorted.length)} of {sorted.length}, newest first
        </span>
        {shown < sorted.length && (
          <Button onClick={() => setShown((n) => n + ENTRIES_PAGE)} data-testid="rule-tests-entries-more">
            Show {ENTRIES_PAGE} more
          </Button>
        )}
      </div>
    </div>
  );
}

// ---- Pre-registration -------------------------------------------------------

const PREREG_LABELS: Record<string, string> = {
  start_date: "Start date",
  control_arm: "Control arm",
  control_setting: "Control setting",
  planned_entries: "Planned entries",
  planned_days: "Planned sessions",
  min_divergent: "Min divergent pairs per arm",
  min_divergent_weeks: "Min divergent weeks per arm",
  min_agreement_entries: "Min entries for A-shadow agreement",
  min_comparable_closes: "Min comparable closes",
  min_shadow_agreement: "Min A-shadow agreement",
  max_row_lost_share: "Max lost-leg share",
  benchmark_symbol: "Benchmark",
  hard_stop_weeks: "Hard stop (weeks)",
  one_sided_alpha: "One-sided alpha",
  bootstrap_draws: "Bootstrap draws",
  bootstrap_seed: "Bootstrap seed",
  activation_multiple: "ATR stop multiple at activation (k_act, every arm)",
};

function PreregTab({
  study: s,
  detail,
  detailError,
}: {
  study: ReadableStudy;
  detail: RuleStudyDetailResponse | null;
  detailError: string | null;
}) {
  const p = s.preregistered as unknown as Record<string, unknown>;
  const rows = Object.keys(PREREG_LABELS)
    .filter((k) => p[k] !== undefined && p[k] !== null)
    .map((k) => {
      const v = p[k];
      const shown = k === "min_shadow_agreement" || k === "max_row_lost_share" ? pctOrUnavailable(v as number, 0) : String(v);
      return [PREREG_LABELS[k], shown] as const;
    });
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)" }}>
      <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: 0 }}>
        Registered before any data was read. Read-only: a change is a dated amendment in <span style={MONO}>{s.doc_path}</span>.
      </p>
      <Table style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid={`rule-tests-prereg-${s.study_id}`}>
        <tbody>
          <tr>
            <td style={{ color: theme.textSecondary }}>Arms</td>
            <td style={{ ...MONO, textAlign: "right" }}>
              {Object.entries(s.preregistered.arms).map(([a, m]) => `${a}=${m}`).join(", ")}
            </td>
          </tr>
          {s.kind === "exit_rules" && s.preregistered.exit_profiles ? (
            <tr data-testid={`rule-tests-prereg-exit-rules-${s.study_id}`}>
              <td style={{ color: theme.textSecondary }}>Exit rules (signal exit first)</td>
              <td style={{ ...MONO, textAlign: "right" }}>
                {Object.keys(s.preregistered.arms)
                  .sort()
                  .map((a) => `${a}: ${exitRuleText(s.preregistered.exit_profiles?.[a])}`)
                  .join("; ")}
              </td>
            </tr>
          ) : null}
          {rows.map(([k, v]) => (
            <tr key={k}>
              <td style={{ color: theme.textSecondary }}>{k}</td>
              <td style={{ ...MONO, textAlign: "right" }}>{v}</td>
            </tr>
          ))}
          <tr>
            <td style={{ color: theme.textSecondary }}>Live control value</td>
            <td style={{ ...MONO, textAlign: "right" }}>{numOrUnavailable(s.live_control_value)}</td>
          </tr>
        </tbody>
      </Table>
      <div data-testid={`rule-tests-amendments-${s.study_id}`}>
        <h4 style={{ fontSize: "var(--t-caption)", textTransform: "uppercase", letterSpacing: "0.05em", color: theme.textSecondary, margin: "0 0 var(--s-2)" }}>
          Amendments
        </h4>
        {detailError ? (
          <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>{unavailable(detailError)}</div>
        ) : detail == null ? (
          <Loading lines={2} />
        ) : detail.amendments == null ? (
          <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>{unavailable(detail.amendments_error)}</div>
        ) : detail.amendments.length === 0 ? (
          <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>No amendments.</div>
        ) : (
          <ol style={{ margin: 0, paddingLeft: "1.2em", fontSize: "var(--t-caption)", display: "flex", flexDirection: "column", gap: 4 }}>
            {detail.amendments.map((a, i) => (
              <li key={i}>{a.title}</li>
            ))}
          </ol>
        )}
      </div>
    </div>
  );
}

// ---- Results ----------------------------------------------------------------

function ResultsTab({ study: s }: { study: ReadableStudy }) {
  if (s.read_state === "frozen") {
    if (s.kind === "exit" || s.kind === "exit_rules") return <FrozenResults study={s} />;
    return (
      <Notice variant="info">
        The read is frozen. This screen shows verdicts for exit studies only so far; the frozen read for this study is in{" "}
        <span style={MONO}>OUTPUT_DIR/rule_studies/{s.study_id}_read.json</span>.
      </Notice>
    );
  }
  return (
    <Locked testId={`rule-tests-results-locked-${s.study_id}`}>
      <strong>Results unlock when the read is frozen.</strong> The verdict per arm ({VERDICT_LIST}), the paired difference and its lower bound appear here once the daily report freezes the read.
      Current state: {stateLabel(s.read_state)}.
      {s.progress?.read_point_reason ? ` ${s.progress.read_point_reason}.` : ""}
    </Locked>
  );
}

// ---------------------------------------------------------------------------
// Control room
// ---------------------------------------------------------------------------

function ControlRoom({
  studies,
  promotions,
}: {
  studies: RuleStudy[];
  promotions: ReturnType<typeof useApi<RuleStudyPromotionsResponse>>;
}) {
  return (
    <section data-testid="rule-tests-control-room" style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)" }}>
      <h2 style={{ fontSize: "var(--t-title)", margin: 0, color: theme.textPrimary }}>Control room</h2>
      <div style={{ display: "grid", gap: "var(--s-3)", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 300px), 1fr))" }}>
        <AutoAdoptCard promotions={promotions} />
        <LiveSettingsCard studies={studies} />
        <DailyReadCard />
      </div>
      <AdoptionHistory promotions={promotions} />
      <ActivityLog studies={studies} promotions={promotions.data} />
    </section>
  );
}

function AutoAdoptCard({ promotions }: { promotions: ReturnType<typeof useApi<RuleStudyPromotionsResponse>> }) {
  const d = promotions.data;
  const [pending, setPending] = useState<boolean | null>(null);
  const [typed, setTyped] = useState("");
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);

  const save = async () => {
    if (pending == null) return;
    setSaving(true);
    try {
      const res = await api.updateFeatureFlags({ [AUTO_ADOPT_KEY]: pending }, { [AUTO_ADOPT_KEY]: typed });
      const rejected = res.rejected?.[AUTO_ADOPT_KEY];
      if (rejected) {
        setMessage({ ok: false, text: `Not saved: ${rejected}` });
      } else {
        setMessage({ ok: true, text: res.note ?? `Auto-adoption turned ${pending ? "on" : "off"}.` });
        promotions.reload();
      }
      setPending(null);
      setTyped("");
    } catch (e) {
      setMessage({ ok: false, text: `Not saved: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setSaving(false);
    }
  };

  const bound = d?.cumulative_false_adoption_bound;
  return (
    <Section
      title="Auto-adoption"
      tip="When on, a study whose frozen read says ADOPT changes its one paper-only setting automatically, audited, with a push alert and a rollback. It never touches real money, Robinhood or credentials."
      testId="rule-tests-auto-adopt"
    >
      {promotions.loading && !d && <Loading lines={2} />}
      {promotions.error && <ErrorState message={promotions.error} status={promotions.status} onRetry={promotions.reload} />}
      {!promotions.error && d && (
        <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
          {d.error && <Notice variant="warn">{d.error}</Notice>}
          {d.auto_adopt_enabled == null ? (
            <div style={{ color: theme.textMuted }}>{unavailable("setting unreadable")}</div>
          ) : (
            <Toggle
              checked={d.auto_adopt_enabled}
              onChange={(next) => {
                setMessage(null);
                setPending(next);
              }}
              label={`Adopt frozen ADOPT reads automatically (${d.auto_adopt_enabled ? "on" : "off"})`}
              dataTestId="rule-tests-auto-adopt-toggle"
            />
          )}
          <div style={{ fontSize: "var(--t-caption)", color: theme.textSecondary }} data-testid="rule-tests-bound">
            Adoptions so far: <span style={MONO}>{numOrUnavailable(d.adoptions)}</span>
            {" · "}
            Chance at least one was a false positive (upper bound, Σα capped at 100%):{" "}
            <span style={MONO}>{bound == null ? unavailable(d.bound_note) : pctOrUnavailable(bound, 1)}</span>
          </div>
          {message && (
            <Notice variant={message.ok ? "success" : "warn"} data-testid="rule-tests-auto-adopt-result">
              {message.text}
            </Notice>
          )}
        </div>
      )}
      {pending != null && (
        <Modal ariaLabel="Confirm auto-adoption change" onClose={() => setPending(null)}>
          <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)", padding: "var(--s-2)" }}>
            <h3 style={{ margin: 0 }}>Turn auto-adoption {pending ? "on" : "off"}?</h3>
            <p style={{ margin: 0, fontSize: "var(--t-caption)", color: theme.textSecondary }}>
              {pending
                ? "A frozen ADOPT read will change its paper setting without asking. Paper closes under an adopted rule feed production Kelly and the trade count."
                : "A frozen ADOPT read becomes a recommendation you apply by hand."}{" "}
              Type <span style={MONO}>{AUTO_ADOPT_KEY}</span> to confirm.
            </p>
            <Input
              id="rule-tests-auto-adopt-confirm"
              label="Setting name"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
            />
            <div style={{ display: "flex", gap: "var(--s-2)", justifyContent: "flex-end" }}>
              <Button onClick={() => setPending(null)}>Cancel</Button>
              <Button
                variant="primary"
                pending={saving}
                disabled={typed !== AUTO_ADOPT_KEY}
                onClick={save}
                data-testid="rule-tests-auto-adopt-save"
              >
                Save
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </Section>
  );
}

function LiveSettingsCard({ studies }: { studies: RuleStudy[] }) {
  return (
    <Section
      title="Live control settings"
      tip="Each study runs only while the live setting equals its control arm. If they differ, the study pauses: no new legs open and existing legs run to exit."
      testId="rule-tests-live-settings"
    >
      {studies.length === 0 ? (
        <div className="empty">No studies.</div>
      ) : (
        <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "flex", flexDirection: "column", gap: "var(--s-2)", fontSize: "var(--t-caption)" }}>
          {studies.map((s) => {
            const p = s.preregistered;
            const armA = p ? p.arms[p.control_arm] : null;
            return (
              <li key={s.study_id} data-testid={`rule-tests-live-${s.study_id}`}>
                <div style={{ fontWeight: 600 }}>
                  {shortName(s)}{" "}
                  <span style={{ color: s.paused ? theme.caution : theme.growth, fontWeight: 400, overflowWrap: "anywhere" }}>
                    {s.paused == null ? "pause state unavailable" : s.paused ? `paused (${s.pause_reason ?? "reason unavailable"})` : "running"}
                  </span>
                </div>
                {p && p.control_setting ? (
                  <div style={{ color: theme.textSecondary }}>
                    <span style={MONO}>{p.control_setting}</span> = {numOrUnavailable(s.live_control_value)}
                    {s.kind === "sizing" ? (
                      " (arm B's weight; paused when it differs from its value at activation)"
                    ) : (
                      <>
                        {" "}· arm {p.control_arm} = {numOrUnavailable(armA)}
                      </>
                    )}
                    {s.kind === "deferral" ? " (recorded only: both arms stop at the live value; never paused on)" : null}
                    {s.kind === "exit_rules"
                      ? " (every arm stops at the value in force at activation; paused when the live value differs from it)"
                      : null}
                  </div>
                ) : null}
                {p && s.kind === "entry" ? <EntryRulesCheck study={s} /> : null}
              </li>
            );
          })}
        </ul>
      )}
      <div style={{ marginTop: "var(--s-2)", fontSize: "var(--t-caption)" }}>
        <Link to={CONTROLS_LINK}>Open the trade quality controls</Link>
      </div>
    </Section>
  );
}

/** Each live paper entry rule next to the entry study's control arm (settings only: safe before a read). */
function EntryRulesCheck({ study: s }: { study: RuleStudy }) {
  const arm = s.preregistered?.control_arm ?? "A";
  const rows = s.entry_rules_check;
  if (!rows || rows.length === 0) {
    return (
      <div style={{ color: theme.textSecondary }}>
        Live entry rules must match arm {arm}&apos;s (see the Arms tab). The per-rule comparison is unavailable.
      </div>
    );
  }
  // A compact list, not a table: this card sits in a narrow column.
  return (
    <ul
      data-testid={`rule-tests-entry-rules-${s.study_id}`}
      style={{ listStyle: "none", margin: "var(--s-1) 0 0", padding: 0, display: "flex", flexDirection: "column", gap: 2 }}
    >
      {rows.map((r) => (
        <li
          key={r.rule}
          data-testid={`rule-tests-entry-rule-${s.study_id}-${r.rule}`}
          title={r.setting}
          style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", gap: "0 var(--s-2)" }}
        >
          <span style={{ color: theme.textSecondary }}>{r.label}</span>
          <span>
            live{" "}
            <strong data-testid="live" style={{ fontStyle: r.live_readable ? "normal" : "italic" }}>
              {fmtRuleValue(r, "live")}
            </strong>{" "}
            · arm {arm} <strong data-testid="control">{fmtRuleValue(r, "control")}</strong>{" "}
            <span
              data-testid="match"
              style={{ color: r.matches == null ? theme.textMuted : r.matches ? theme.growth : theme.caution }}
            >
              {r.matches == null ? "(unavailable)" : r.matches ? "✓ matches" : "✗ differs: study paused"}
            </span>
          </span>
        </li>
      ))}
    </ul>
  );
}

function DailyReadCard() {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(REPORT_CMD);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };
  return (
    <Section
      title="Daily read"
      tip="The read is never computed by this screen. A daily job freezes it once a study reaches its read point."
      testId="rule-tests-daily-read"
    >
      <p style={{ margin: 0, fontSize: "var(--t-caption)", color: theme.textSecondary }}>
        The launchd job <span style={MONO}>{DAILY_JOB}</span> runs the report once a day. It freezes a study&apos;s read when
        the read point is reached, then auto-adoption acts on it. To run it now, use a terminal:
      </p>
      <div style={{ display: "flex", gap: "var(--s-2)", alignItems: "center", marginTop: "var(--s-2)", flexWrap: "wrap" }}>
        <code style={{ ...MONO, fontSize: "var(--t-caption)", padding: "4px 8px", background: theme.surface2, borderRadius: 4, overflowX: "auto", maxWidth: "100%" }}>
          {REPORT_CMD}
        </code>
        <Button onClick={copy}>{copied ? "Copied" : "Copy"}</Button>
      </div>
    </Section>
  );
}

function AdoptionHistory({ promotions }: { promotions: ReturnType<typeof useApi<RuleStudyPromotionsResponse>> }) {
  const d = promotions.data;
  const [target, setTarget] = useState<RuleStudyPromotionRow | null>(null);
  return (
    <Section
      title="Adoption history"
      tip="Every decision the auto-adoption job recorded. An applied adoption can be rolled back while its setting still has the adopted value."
      testId="rule-tests-adoptions"
    >
      {promotions.loading && !d && <Loading lines={2} />}
      {!promotions.error && d && (
        d.rows.length === 0 ? (
          <div className="empty" data-testid="rule-tests-adoptions-empty">
            {d.error ? unavailable(d.error) : "No adoptions yet. A study adopts only after its frozen read says ADOPT."}
          </div>
        ) : (
          <div style={{ overflowX: "auto" }}>
            <Table style={{ width: "100%", fontSize: "var(--t-caption)" }}>
              <thead>
                <tr>
                  <th style={{ textAlign: "left" }}>When</th>
                  <th style={{ textAlign: "left" }}>Study</th>
                  <th style={{ textAlign: "left" }}>Arm</th>
                  <th style={{ textAlign: "left" }}>Setting</th>
                  <th style={{ textAlign: "left" }}>Change</th>
                  <th style={{ textAlign: "left" }}>Status</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {d.rows.map((r) => (
                  <tr key={r.id} data-testid={`rule-tests-adoption-${r.id}`}>
                    <td>{r.status_since ? fmtDateTime(r.status_since) : "unavailable"}</td>
                    <td>{r.study_id}</td>
                    <td>{r.arm ?? "—"}</td>
                    <td style={MONO}>{r.key ?? "—"}</td>
                    <td style={MONO}>
                      {r.key ? `${String(r.value_before ?? "unavailable")} → ${String(r.value_after ?? "unavailable")}` : "—"}
                    </td>
                    <td title={r.reason ?? undefined}>
                      {r.status}
                      {r.reason ? <div style={{ color: theme.textMuted }}>{r.reason}</div> : null}
                    </td>
                    <td>
                      {r.status === "applied" && (
                        <Button
                          onClick={() => setTarget(r)}
                          disabled={d.rollback_writes_enabled === false}
                          title={d.rollback_writes_enabled === false ? "Settings writes are off (GENERAL_SETTINGS_WRITES_ENABLED)" : undefined}
                          data-testid={`rule-tests-rollback-${r.id}`}
                        >
                          Roll back
                        </Button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </Table>
          </div>
        )
      )}
      {target && <RollbackModal row={target} onClose={() => setTarget(null)} onDone={promotions.reload} />}
    </Section>
  );
}

function RollbackModal({ row, onClose, onDone }: { row: RuleStudyPromotionRow; onClose: () => void; onDone: () => void }) {
  const preview = useApi<RuleStudyRollbackResult>(() => api.rollbackRuleStudyPromotion(row.id, true), [row.id]);
  const [result, setResult] = useState<RuleStudyRollbackResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const go = async () => {
    setBusy(true);
    setErr(null);
    try {
      const r = await api.rollbackRuleStudyPromotion(row.id, false);
      setResult(r);
      onDone();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };
  const canGo = preview.data?.status === "would_rollback" && result == null;
  return (
    <Modal ariaLabel="Roll back adoption" onClose={onClose}>
      <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)", padding: "var(--s-2)" }} data-testid="rule-tests-rollback-modal">
        <h3 style={{ margin: 0 }}>Roll back {row.study_id} arm {row.arm ?? "?"}?</h3>
        <p style={{ margin: 0, fontSize: "var(--t-caption)", color: theme.textSecondary }}>
          Restores <span style={MONO}>{row.key ?? "the setting"}</span> to its value before the adoption. Paper only. The study
          is not re-armed; record the rollback in the README&apos;s adoption ledger.
        </p>
        {preview.loading && !preview.data && <Loading lines={2} />}
        {preview.error && <ErrorState message={preview.error} status={preview.status} onRetry={preview.reload} />}
        {preview.data && result == null && (
          <Notice variant={preview.data.status === "would_rollback" ? "info" : "warn"} data-testid="rule-tests-rollback-preview">
            Preview: {preview.data.status} — {preview.data.reason}
          </Notice>
        )}
        {result && (
          <Notice variant={result.status === "rolled_back" ? "success" : "warn"} data-testid="rule-tests-rollback-result">
            {result.status}: {result.reason}
            {result.applies === "next_daemon_cycle" ? " Takes effect on the daemon's next cycle." : ""}
          </Notice>
        )}
        {err && <Notice variant="warn">{err}</Notice>}
        <div style={{ display: "flex", gap: "var(--s-2)", justifyContent: "flex-end" }}>
          <Button onClick={onClose}>{result ? "Close" : "Cancel"}</Button>
          {result == null && (
            <Button variant="primary" disabled={!canGo} pending={busy} onClick={go} data-testid="rule-tests-rollback-confirm">
              Roll back
            </Button>
          )}
        </div>
      </div>
    </Modal>
  );
}

interface LogEvent {
  date: string | null;
  text: string;
  key: string;
}

function ActivityLog({ studies, promotions }: { studies: RuleStudy[]; promotions: RuleStudyPromotionsResponse | null }) {
  const events = useMemo(() => {
    const out: LogEvent[] = [];
    for (const s of studies) {
      if (s.preregistered?.start_date) {
        out.push({ date: s.preregistered.start_date, text: `${shortName(s)} started collecting`, key: `start-${s.study_id}` });
      }
      if (s.frozen_read?.today_et) {
        out.push({ date: s.frozen_read.today_et, text: `${shortName(s)} read frozen`, key: `frozen-${s.study_id}` });
      }
      if (s.paused) {
        out.push({ date: null, text: `${shortName(s)} is paused (${s.pause_reason ?? "reason unavailable"})`, key: `pause-${s.study_id}` });
      }
    }
    for (const r of promotions?.rows ?? []) {
      out.push({
        date: r.status_since ?? r.created_at,
        text: `${r.study_id}${r.arm ? ` arm ${r.arm}` : ""}: ${r.status}${r.key ? ` (${r.key})` : ""}`,
        key: `promo-${r.id}`,
      });
    }
    return out.sort((a, b) => (b.date ?? "9999").localeCompare(a.date ?? "9999"));
  }, [studies, promotions]);
  return (
    <Section title="Activity" tip="Study starts, frozen reads, pauses and adoption decisions, newest first. Amendments are on each study's Pre-registration tab." testId="rule-tests-activity">
      {events.length === 0 ? (
        <div className="empty">No activity yet.</div>
      ) : (
        <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "flex", flexDirection: "column", gap: 4, fontSize: "var(--t-caption)" }}>
          {events.map((e) => (
            <li key={e.key} style={{ display: "flex", gap: "var(--s-2)" }}>
              <span style={{ ...MONO, color: theme.textMuted, minWidth: "8em" }}>{e.date ? fmtDate(e.date) : "now"}</span>
              <span>{e.text}</span>
            </li>
          ))}
        </ul>
      )}
    </Section>
  );
}
