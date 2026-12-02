import { useCallback, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { api } from "../api/client";
import type {
  ExperimentFamilyMeta,
  ExperimentLedger,
  ExperimentRow,
  ExperimentStatus,
  ExperimentsSnapshot,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { ErrorState, Loading, Notice, StaleDataNotice } from "../components/ui";
import { SleeveDetailDrawer } from "../components/SleeveDetailDrawer";
import { M1StudyPanel } from "../components/M1StudyPanel";
import { LabScoreboard } from "../components/LabScoreboard";
import { TestingHealthStrip } from "../components/TestingHealthStrip";
import { TabGuide } from "../components/TabGuide";
import { fmtDate, fmtDateTime, fmtNum, fmtPct, fmtUsd, timeAgo } from "../format";
import { theme } from "../theme";

/**
 * Experiments — one leaderboard of every paper sleeve, rule-study arm, shadow leg and lab arm
 * against its control, with a per-sleeve detail drawer (components/SleeveDetailDrawer.tsx).
 *
 * Isolation: nothing here feeds the paper track record or Kelly; only the `main_pipeline` row
 * is the track record, and the lab arms are a separate ledger. A value the backend could not
 * measure is null with a reason and renders "—" (CONSTRAINT #4), never 0. Units: every *_pct,
 * win_rate and progress is a fraction → fmtPct with `fromFraction`.
 *
 * M1 (operator, 2026-11-27): until M1's read is frozen the backend computes every module-sleeve
 * outcome over trips entered on or before the cutoff only (`basis: "seen_before_m1"`); those rows
 * carry a "seen data" chip, and the M1 panel shows progress (counts) or, once frozen, the verdicts.
 */

/**
 * Families come from the API (`families`, named once in pilots/experiments.py::FAMILY_META);
 * this list is only the fallback for an older backend that does not send them. Any row whose
 * family is in neither list is still shown, under its own id: a new strategy, sleeve or study
 * appears without editing this file.
 */
const FALLBACK_FAMILIES: ExperimentFamilyMeta[] = [
  { id: "main_pipeline", label: "Main pipeline", short: "main" },
  { id: "module_sleeve", label: "Module sleeves", short: "module" },
  { id: "forward_test", label: "Forward tests", short: "forward test" },
  { id: "rule_arm", label: "Rule arms", short: "rule arm" },
  { id: "shadow_arm", label: "Shadow arms", short: "shadow" },
  { id: "lab", label: "Lab arms", short: "lab" },
  { id: "other", label: "Other strategies", short: "other" },
];

/** The API's families (or the fallback), plus any family a row carries that neither names. */
export function familyList(data: Pick<ExperimentsSnapshot, "families" | "rows">): ExperimentFamilyMeta[] {
  const base = data.families && data.families.length > 0 ? data.families : FALLBACK_FAMILIES;
  const out = [...base];
  const seen = new Set<string>(base.map((f) => f.id));
  for (const r of data.rows) {
    if (!seen.has(r.family)) {
      seen.add(r.family);
      out.push({ id: r.family, label: r.family, short: r.family });
    }
  }
  return out;
}

type LedgerFilter = "all" | ExperimentLedger;
const LEDGER_ORDER = ["main", "sleeves", "lab", "shadow"];
const LEDGER_LABEL: Record<string, string> = { main: "Main", sleeves: "Sleeves", lab: "Lab", shadow: "Shadow" };

/** Whether a row belongs under a ledger chip. A "+"-joined ledger ("main+sleeves": a paper sleeve
 *  with new trades on the sleeves ledger and legacy ones still on main) is on EACH ledger it names,
 *  so it shows under both chips instead of only under "All". */
export function experimentRowOnLedger(row: Pick<ExperimentRow, "ledger">, filter: LedgerFilter): boolean {
  if (filter === "all") return true;
  return String(row.ledger ?? "").split("+").includes(filter);
}

/** "main+sleeves" -> "Main + Sleeves"; unknown names pass through. */
export function ledgerLabel(ledger: string | null | undefined): string {
  if (!ledger) return "—";
  return ledger.split("+").map((k) => LEDGER_LABEL[k] ?? k).join(" + ");
}

/** "All", then every ledger the API reports (known ones first), so a new ledger gets a chip. */
export function ledgerFilters(ledgers: ExperimentsSnapshot["ledgers"]): Array<{ id: LedgerFilter; label: string }> {
  const keys = Object.keys(ledgers ?? {});
  const ordered = [
    ...LEDGER_ORDER.filter((k) => keys.includes(k)),
    ...keys.filter((k) => !LEDGER_ORDER.includes(k)).sort(),
  ];
  return [{ id: "all", label: "All" }, ...ordered.map((k) => ({ id: k, label: LEDGER_LABEL[k] ?? k }))];
}

/** A family's rows split by `group` (study, strategy, lab group) when they span more than one,
 *  so a new test group shows up as its own block; one block (null) otherwise. */
function subGroups(rows: ExperimentRow[]): Array<{ group: string | null; rows: ExperimentRow[] }> {
  const keys = Array.from(new Set(rows.map((r) => r.group ?? "")));
  if (keys.length <= 1) return [{ group: null, rows }];
  return keys
    .sort()
    .map((k) => ({ group: k === "" ? "ungrouped" : k, rows: rows.filter((r) => (r.group ?? "") === k) }));
}

const STATUS_VIEW: Record<ExperimentStatus, { glyph: "●" | "▲"; text: string; cls: string }> = {
  collecting: { glyph: "●", text: "Collecting", cls: "badge-neutral" },
  ready: { glyph: "●", text: "Ready", cls: "badge-good" },
  decided: { glyph: "●", text: "Decided", cls: "badge-good" },
  adopted: { glyph: "●", text: "Adopted", cls: "badge-good" },
  control: { glyph: "●", text: "Control", cls: "badge-neutral" },
  rolled_back: { glyph: "▲", text: "Rolled back", cls: "badge-warn" },
  not_started: { glyph: "▲", text: "Not started", cls: "badge-neutral" },
  unavailable: { glyph: "▲", text: "Unavailable", cls: "badge-warn" },
};

export function StatusBadge({ status, reason }: { status: ExperimentStatus; reason?: string | null }) {
  const v = STATUS_VIEW[status] ?? { glyph: "▲" as const, text: String(status), cls: "badge-neutral" };
  return (
    <span className={`badge ${v.cls}`} title={reason ?? undefined} data-testid={`status-${status}`}>
      <span aria-hidden="true">{v.glyph}</span>
      {v.text}
    </span>
  );
}

function closedNeeded(r: ExperimentRow): string {
  const closed = r.n_closed == null ? "—" : String(r.n_closed);
  const needed = r.n_needed == null ? "—" : String(r.n_needed);
  return `${closed} / ${needed}${r.n_unit ? ` ${r.n_unit}` : ""}`;
}

function etaText(r: ExperimentRow): string {
  if (r.eta_date) return fmtDate(r.eta_date);
  return r.eta_reason ?? "—";
}

const muted = { color: theme.textMuted } as const;

function Tiles({ data }: { data: ExperimentsSnapshot }) {
  const rows = data.rows;
  const tr = data.track_record;
  // Paper sleeves only: controls are baselines and shadow legs are virtual (no capital).
  const live = rows.filter(
    (r) =>
      r.family !== "main_pipeline" &&
      r.family !== "shadow_arm" &&
      r.status !== "control" &&
      r.status !== "not_started" &&
      r.status !== "unavailable"
  );
  const liveByFamily = familyList(data)
    .filter((f) => f.id !== "main_pipeline")
    .map((f) => [f, live.filter((r) => r.family === f.id).length] as const)
    .filter(([, n]) => n > 0);
  const decided = rows.filter((r) => r.status === "decided" || r.status === "adopted" || r.status === "rolled_back");
  // One study is one read: count distinct groups, not the arms that share it.
  const decidedStudies = new Set(decided.map((r) => r.group ?? r.sleeve_id));
  const modules = rows.filter((r) => r.family === "module_sleeve" && r.status !== "control");
  const measurable = modules.filter((r) => r.control?.excess_pct != null);
  const beating = measurable.filter((r) => (r.control?.excess_pct ?? 0) > 0);
  const seenOnly = measurable.find((r) => r.basis === "seen_before_m1")?.as_of_cutoff ?? null;
  // One promotion is applied to both the rulearm/ and the shadow/ row of an arm: count (group, arm) once.
  const armKey = (r: ExperimentRow) => `${r.group ?? ""}|${r.sleeve_id.split("/").pop() ?? r.sleeve_id}`;
  const adopted = new Set(rows.filter((r) => r.status === "adopted").map(armKey));
  const rolledBack = new Set(rows.filter((r) => r.status === "rolled_back").map(armKey));
  const pace = tr.kelly_pace;

  return (
    <div className="tiles" data-testid="experiments-tiles" style={{ marginBottom: "var(--s-4)" }}>
      <div className="tile" data-testid="tile-track-record">
        <div className="tile-label">Main track record</div>
        <div className="tile-value num">
          {tr.closed == null || tr.target == null ? "—" : `${tr.closed} / ${tr.target}`}
        </div>
        <div style={{ ...muted, fontSize: "var(--t-footnote)", marginTop: 4 }}>
          {tr.closed == null || tr.target == null
            ? (tr.reason ?? "Track record unavailable.")
            : pace?.projected_date
              ? `Kelly sample projected ${fmtDate(pace.projected_date)}`
              : (pace?.reason ?? "Kelly pace date unavailable.")}
        </div>
      </div>
      <div className="tile" data-testid="tile-live-sleeves">
        <div className="tile-label">Paper sleeves (ex. controls)</div>
        <div className="tile-value num">{live.length}</div>
        <div style={{ ...muted, fontSize: "var(--t-footnote)", marginTop: 4 }}>
          {liveByFamily.length ? liveByFamily.map(([f, n]) => `${n} ${f.short}`).join(" · ") : "None running."}
        </div>
      </div>
      <div className="tile" data-testid="tile-decided">
        <div className="tile-label">Reads decided</div>
        <div className="tile-value num">{decidedStudies.size}</div>
        <div style={{ ...muted, fontSize: "var(--t-footnote)", marginTop: 4 }}>Studies with a frozen pre-registered read.</div>
      </div>
      <div className="tile" data-testid="tile-beating">
        <div className="tile-label">Beating control</div>
        <div className="tile-value num">{measurable.length === 0 ? "—" : `${beating.length} of ${measurable.length}`}</div>
        <div style={{ ...muted, fontSize: "var(--t-footnote)", marginTop: 4 }}>
          {measurable.length === 0
            ? "No module sleeve has a measurable excess yet."
            : `Module sleeves with a measurable excess; ${modules.length - measurable.length} not yet measurable.`}
          {seenOnly ? ` Trips entered on or before ${seenOnly} only, while M1 collects.` : ""}
        </div>
      </div>
      <div className="tile" data-testid="tile-adoptions">
        <div className="tile-label">Adoptions</div>
        <div className="tile-value num">{adopted.size}</div>
        <div style={{ ...muted, fontSize: "var(--t-footnote)", marginTop: 4 }}>
          {rolledBack.size ? `${rolledBack.size} rolled back` : "None rolled back."}
        </div>
      </div>
    </div>
  );
}

function Runway({ rows }: { rows: ExperimentRow[] }) {
  const items = rows.filter((r) => r.status !== "control");
  if (items.length === 0) return null;
  return (
    <section aria-labelledby="runway-heading" data-testid="sample-runway" style={{ marginTop: "var(--s-5)" }}>
      <h2 id="runway-heading" style={{ fontSize: "var(--t-title)", margin: "0 0 var(--s-1)" }}>
        Sample runway
      </h2>
      <p className="screen-sub" style={{ marginBottom: "var(--s-3)" }}>
        How far each sleeve is toward its minimum sample. A bar appears only when the minimum counts the same thing as the
        closed count; otherwise the runway is unknown and shows “—”.
      </p>
      <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
        {items.map((r, i) => {
          const labelId = `runway-label-${i}`;
          return (
            <li key={r.sleeve_id} data-testid={`runway-${r.sleeve_id}`} style={{ display: "grid", gridTemplateColumns: "minmax(120px, 1.2fr) 2fr minmax(90px, auto)", gap: "var(--s-3)", alignItems: "center" }}>
              <span id={labelId} style={{ overflowWrap: "anywhere", fontSize: "var(--t-footnote)" }}>{r.sleeve_id}</span>
              {r.progress != null && Number.isFinite(r.progress) ? (
                <progress
                  className="runway-progress"
                  max={1}
                  value={Math.min(Math.max(r.progress, 0), 1)}
                  aria-labelledby={labelId}
                  data-testid={`runway-bar-${r.sleeve_id}`}
                />
              ) : (
                <span style={{ ...muted, fontSize: "var(--t-footnote)" }} data-testid={`runway-none-${r.sleeve_id}`}>
                  — {r.eta_reason ?? ""}
                </span>
              )}
              <span className="num" style={{ fontSize: "var(--t-footnote)", textAlign: "right" }}>
                {r.progress != null && Number.isFinite(r.progress) ? fmtPct(r.progress, 0, { fromFraction: true }) : "—"}
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export type ExperimentsView = "leaderboard" | "scoreboard";

/** Experiments: two views of the same paper tests. "Leaderboard" (default) is the per-sleeve table;
 *  "Scoreboard" is the paper lab scoreboard (components/LabScoreboard.tsx): everything being
 *  tested, by kind, with its control, counts and read date. The view is the `?view=` query, so it
 *  is linkable, and only the active view fetches. */
export function Experiments() {
  const [params, setParams] = useSearchParams();
  const view: ExperimentsView = params.get("view") === "scoreboard" ? "scoreboard" : "leaderboard";
  const setView = (v: ExperimentsView) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (v === "scoreboard") next.set("view", v);
        else next.delete("view");
        return next;
      },
      { replace: true }
    );
  return (
    <div className="screen" data-testid="experiments-screen">
      <h1 className="screen-title">Experiments</h1>
      <p className="screen-sub" style={{ marginBottom: "var(--s-4)" }}>
        Every paper sleeve, rule-study arm and lab arm against its control. Nothing here counts toward the paper track
        record or Kelly except the main pipeline’s own closed trades.
      </p>

      <TabGuide tabKey="experiments" />

      <TestingHealthStrip variant="full" />

      <div className="segmented exp-view-toggle" role="group" aria-label="Experiments view" style={{ width: "auto", display: "inline-flex" }}>
        {(
          [
            ["leaderboard", "Leaderboard"],
            ["scoreboard", "Scoreboard"],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            className={view === id ? "on" : ""}
            aria-pressed={view === id}
            onClick={() => setView(id)}
            data-testid={`experiments-view-${id}`}
            style={{ padding: "0 var(--s-3)" }}
          >
            {label}
          </button>
        ))}
      </div>

      {view === "scoreboard" ? <LabScoreboard /> : <Leaderboard />}
    </div>
  );
}

function Leaderboard() {
  const q = useApi<ExperimentsSnapshot>(() => api.getExperiments(), []);
  const [filter, setFilter] = useState<LedgerFilter>("all");
  const [selected, setSelected] = useState<ExperimentRow | null>(null);
  const triggerRef = useRef<HTMLElement | null>(null);
  const captionId = "experiments-leaderboard-caption";

  const data = q.data;
  const visible = useMemo(
    () => (data ? data.rows.filter((r) => experimentRowOnLedger(r, filter)) : []),
    [data, filter]
  );
  const families = useMemo(() => (data ? familyList(data) : FALLBACK_FAMILIES), [data]);
  const groups = useMemo(
    () =>
      families
        .map((f) => ({ family: f.id, label: f.label, rows: visible.filter((r) => r.family === f.id) }))
        .filter((g) => g.rows.length > 0),
    [visible, families]
  );
  const filters = useMemo(() => (data ? ledgerFilters(data.ledgers) : []), [data]);
  const failedSources = data ? Object.entries(data.sources).filter(([, s]) => !s.ok) : [];

  const closeDrawer = useCallback(() => {
    setSelected(null);
    // Restore focus to the row button that opened the drawer.
    triggerRef.current?.focus();
  }, []);

  return (
    <>
      {q.stale && <StaleDataNotice cachedAt={q.cachedAt} onRetry={q.reload} />}
      {q.loading && !data ? (
        <Loading lines={4} />
      ) : q.error || !data ? (
        <ErrorState message={q.error ?? "No response"} status={q.status} onRetry={q.reload} />
      ) : (
        <>
          <Tiles data={data} />

          {data.error && (
            <Notice variant="warn" style={{ marginBottom: "var(--s-3)" }} data-testid="experiments-error-notice">
              <span>Experiments could not be read, so nothing below is complete: {data.error}</span>
            </Notice>
          )}
          {/* Every ledger but lab (its own notices below), including any new one. */}
          {Object.keys(data.ledgers).filter((k) => k !== "lab").map((k) =>
            data.ledgers[k]?.available === false ? (
              <Notice key={k} variant="warn" style={{ marginBottom: "var(--s-3)" }} data-testid={`ledger-unavailable-${k}`}>
                <span>
                  The {k} ledger is unavailable: {data.ledgers[k].reason ?? "no reason given"}
                </span>
              </Notice>
            ) : null
          )}
          {data.ledgers.lab.available && data.ledgers.lab.started !== true && (
            <Notice variant="info" style={{ marginBottom: "var(--s-3)" }} data-testid="lab-ledger-notice">
              <span>
                Lab arms are a separate paper ledger with their own cash, not the main account.{" "}
                {data.ledgers.lab.reason ??
                  (data.ledgers.lab.started === false ? "The lab ledger has not started." : "Whether the lab ledger has started is unknown.")}
                {data.ledgers.lab.start_date ? ` Planned start ${fmtDate(data.ledgers.lab.start_date)}.` : ""}
              </span>
            </Notice>
          )}
          {data.ledgers.lab.available && data.ledgers.lab.started === true && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "0 0 var(--s-3)" }} data-testid="lab-ledger-note">
              Lab arms trade a separate paper ledger ({fmtUsd(data.ledgers.lab.arm_cash)} per arm), not the main account.
            </p>
          )}

          {data.ledgers.sleeves?.available && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "0 0 var(--s-3)" }} data-testid="sleeves-ledger-note">
              {data.ledgers.sleeves.switched === true
                ? `Paper sleeves open new positions on a separate paper-sleeves ledger since ${
                    data.ledgers.sleeves.switched_at_utc
                      ? fmtDateTime(data.ledgers.sleeves.switched_at_utc)
                      : data.ledgers.sleeves.switch_date
                        ? fmtDate(data.ledgers.sleeves.switch_date)
                        : "the switch"
                  }; positions opened before it wind down on main. Their trips pool both ledgers.`
                : data.ledgers.sleeves.switched === false
                  ? // `switched` is the MARKER only: once the date is reached entries move by date even
                    // before the first cycle records it, so say nothing about where they trade now.
                    data.ledgers.sleeves.switch_date
                    ? `No paper-sleeves ledger switch is recorded yet (switch date ${fmtDate(data.ledgers.sleeves.switch_date)}).`
                    : "No paper-sleeves switch date is set: paper sleeves trade the main account."
                  : "Whether paper sleeves have moved to the separate paper-sleeves ledger is unknown (switch marker unreadable)."}
            </p>
          )}

          {failedSources.length > 0 && (
            <Notice variant="warn" style={{ marginBottom: "var(--s-3)" }} data-testid="experiments-source-notice">
              <span>
                Some sources could not be read, so their rows may be missing or incomplete:
                <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: "var(--s-4)" }}>
                  {failedSources.map(([name, s]) => (
                    <li key={name} data-testid={`source-failed-${name}`}>
                      <strong>{name}</strong>: {s.reason ?? "unavailable"}
                    </li>
                  ))}
                </ul>
              </span>
            </Notice>
          )}

          <M1StudyPanel m1={data.m1} />

          <div style={{ display: "flex", alignItems: "center", gap: "var(--s-3)", flexWrap: "wrap", marginBottom: "var(--s-3)" }}>
            <div className="segmented" role="group" aria-label="Ledger filter" style={{ width: "auto" }}>
              {filters.map((f) => (
                <button
                  key={f.id}
                  type="button"
                  className={filter === f.id ? "on" : ""}
                  aria-pressed={filter === f.id}
                  onClick={() => setFilter(f.id)}
                  data-testid={`ledger-filter-${f.id}`}
                  style={{ padding: "0 var(--s-3)" }}
                >
                  {f.label}
                </button>
              ))}
            </div>
            <span className="muted" style={{ fontSize: "var(--t-footnote)" }}>
              Updated {timeAgo(data.generated_at)}
            </span>
          </div>

          {groups.length === 0 ? (
            <div className="empty" data-testid="experiments-empty">
              <div style={{ fontSize: "var(--t-subhead)", fontWeight: 600, color: "var(--text-secondary)" }}>
                {data.rows.length === 0 ? "No experiments to show" : "No rows in this ledger"}
              </div>
              <div style={{ marginTop: "var(--s-1-5)" }}>
                {data.rows.length === 0
                  ? "No sleeve or arm could be read yet; see the notices above for the sources that failed."
                  : "Pick another ledger to see its rows."}
              </div>
            </div>
          ) : (
            <div
              role="region"
              tabIndex={0}
              aria-labelledby={captionId}
              className="exp-table-wrap"
              data-testid="experiments-table-region"
            >
              <table className="exp-table" data-testid="experiments-table">
                <caption id={captionId}>Experiments leaderboard, grouped by family</caption>
                <thead>
                  <tr>
                    <th scope="col">Sleeve / arm</th>
                    <th scope="col">Ledger</th>
                    <th scope="col" className="num">Closed / needed</th>
                    <th scope="col">Read ETA</th>
                    <th scope="col" className="num">Expectancy</th>
                    <th scope="col" className="num">vs control</th>
                    <th scope="col" className="num">Sharpe</th>
                    <th scope="col">Status</th>
                  </tr>
                </thead>
                {groups.map((g) => (
                  <tbody key={g.family} data-testid={`family-${g.family}`}>
                    <tr className="exp-group-row">
                      <th scope="rowgroup" colSpan={8}>{g.label}</th>
                    </tr>
                    {subGroups(g.rows).flatMap((sg) => [
                      ...(sg.group != null
                        ? [
                            <tr key={`sub-${g.family}-${sg.group}`} className="exp-subgroup-row" data-testid={`group-${g.family}-${sg.group}`}>
                              <th scope="rowgroup" colSpan={8} style={{ fontWeight: 500, color: "var(--text-secondary)", paddingLeft: "var(--s-4)" }}>
                                {sg.group}
                              </th>
                            </tr>,
                          ]
                        : []),
                      ...sg.rows.map((r) => (
                      <tr key={r.sleeve_id} data-testid={`row-${r.sleeve_id}`}>
                        <th scope="row">
                          <button
                            type="button"
                            className="exp-row-btn"
                            data-testid={`open-${r.sleeve_id}`}
                            onClick={(e) => {
                              triggerRef.current = e.currentTarget;
                              setSelected(r);
                            }}
                          >
                            {r.sleeve_id}
                          </button>
                          {r.basis === "seen_before_m1" && (
                            <span
                              className="chip"
                              data-testid={`seen-data-${r.sleeve_id}`}
                              title={`Figures cover trips entered on or before ${r.as_of_cutoff ?? "M1's cutoff"} only (already seen). ${r.n_withheld ?? 0} later trip(s) are M1's sample and stay hidden until its read is frozen.`}
                              style={{ marginLeft: 6, fontSize: "var(--t-footnote)" }}
                            >
                              seen data ≤ {r.as_of_cutoff ?? "cutoff"}
                            </span>
                          )}
                        </th>
                        <td data-testid={`ledger-${r.sleeve_id}`}>
                          {ledgerLabel(r.ledger)}
                          {r.legacy_open_on_main != null && r.legacy_open_on_main > 0 && (
                            <span
                              className="muted"
                              title="Positions this sleeve opened before the paper-sleeves switch, still winding down on the main account."
                              style={{ display: "block", fontSize: "var(--t-footnote)" }}
                            >
                              {r.legacy_open_on_main} legacy open on main
                            </span>
                          )}
                        </td>
                        <td className="num" title={r.n_needed == null ? (r.eta_reason ?? undefined) : (r.n_needed_basis ?? undefined)}>
                          {closedNeeded(r)}
                        </td>
                        <td>{etaText(r)}</td>
                        <td className="num" title={r.metrics_reason ?? undefined}>
                          {fmtPct(r.expectancy_pct, 2, { fromFraction: true, signed: true })}
                        </td>
                        <td className="num" title={r.control?.reason ?? undefined}>
                          {fmtPct(r.control?.excess_pct, 2, { fromFraction: true, signed: true })}
                        </td>
                        <td className="num" title={r.metrics_reason ?? undefined}>{fmtNum(r.sharpe_proxy)}</td>
                        <td><StatusBadge status={r.status} reason={r.status_reason ?? r.verdict_reason} /></td>
                      </tr>
                      )),
                    ])}
                  </tbody>
                ))}
              </table>
            </div>
          )}

          <Runway rows={visible} />

          {data.basis_note && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", marginTop: "var(--s-4)" }} data-testid="experiments-basis-note">
              {data.basis_note}
            </p>
          )}
        </>
      )}

      {selected && <SleeveDetailDrawer key={selected.sleeve_id} row={selected} onClose={closeDrawer} />}
    </>
  );
}
