import type { M1Block, M1Verdict } from "../api/types";
import { fmtDateTime, fmtNum } from "../format";
import { theme } from "../theme";
import { Notice } from "./ui";

/**
 * M1 on the Experiments screen (GET /strategy/experiments `m1`; backend
 * `pilots/experiments.py::build_m1_block`): does each signal module's paper sleeve beat the
 * seeded random control? Pre-registered in docs/experiments/m1_module_sleeves.md.
 *
 * Before the read is frozen this shows progress only: qualifying trips per sleeve toward the
 * planned n, weeks elapsed, and when the read is due. Never a mean, a difference or a p (the
 * backend sends none). Once `m1_read.json` is frozen it shows each module's verdict from that
 * file. While M1 collects, every other module-sleeve number on this screen covers only trips
 * entered on or before the cutoff (already-seen data; operator, 2026-11-27).
 *
 * Study dates are shown as ISO dates (YYYY-MM-DD): the read can fall in a later year (hard stop
 * 2027-11-26), and a month-day label would hide that.
 */

const STATE_TEXT: Record<string, string> = {
  collecting: "Collecting",
  frozen: "Read frozen",
  frozen_unreadable: "Read file unreadable",
  data_unavailable: "Unavailable",
};

function verdictTone(v: string | null): string {
  if (v === "PASS") return theme.growth;
  if (v === "UNDERPOWERED") return theme.caution;
  return theme.textSecondary;
}

const VERDICT_TEXT: Record<string, string> = {
  PASS: "Beats the control",
  NOT_DETECTED: "No edge detected",
  UNDERPOWERED: "Underpowered",
};

const muted = { color: theme.textMuted, fontSize: "var(--t-footnote)" } as const;

function Progress({ m1 }: { m1: M1Block }) {
  const p = m1.progress;
  if (!p) return null;
  const eta = p.control_eta;
  const rp = p.read_point;
  const ctrl = p.sleeves.find((s) => s.is_control);
  const modules = p.sleeves.filter((s) => !s.is_control);
  const readDue = rp?.reached
    ? `the read point (${rp.read_day ? rp.read_day : "—"}) has passed: the next daily run freezes the read`
    : rp?.read_day
      ? `read day ${rp.read_day} (${rp.reason === "hard_stop" ? "the hard stop" : `the control's trip number ${m1.planned_n ?? "—"}`})`
      : eta?.eta_date
        ? `projected ${eta.eta_date} at the control's current pace`
        : `no projected date yet (${eta?.eta_unavailable_reason ?? "pace unavailable"})`;
  return (
    <div data-testid="m1-progress">
      <ul style={{ margin: "0 0 var(--s-2)", paddingLeft: "var(--s-4)", fontSize: "var(--t-caption)", color: theme.textSecondary }}>
        <li>
          Control: {ctrl?.n ?? "—"} of {m1.planned_n ?? "—"} trips. Read: {readDue}.
        </li>
        <li>
          {fmtNum(p.weeks_elapsed, 1)} weeks since the first counted day ({m1.first_entry_date ? m1.first_entry_date : "—"});{" "}
          {fmtNum(p.weeks_to_hard_stop, 1)} weeks to the hard stop ({m1.hard_stop ? m1.hard_stop : "—"}).
        </li>
      </ul>
      <div style={{ overflowX: "auto" }}>
        <table className="exp-table" data-testid="m1-progress-table">
          <caption style={{ textAlign: "left", ...muted }}>
            Qualifying round trips per sleeve (counts only), toward {m1.planned_n ?? "—"}; under {m1.floor_n ?? "—"} a
            module is not measured.
          </caption>
          <thead>
            <tr>
              <th scope="col">Sleeve</th>
              <th scope="col" className="num">Trips</th>
              <th scope="col" className="num">Still open</th>
            </tr>
          </thead>
          <tbody>
            {[...modules, ...(ctrl ? [ctrl] : [])].map((s) => (
              <tr key={s.strategy_id} data-testid={`m1-sleeve-${s.strategy_id}`}>
                <th scope="row" style={{ fontWeight: s.is_control ? 600 : 400 }}>
                  {s.is_control ? `${s.strategy_id} (control)` : s.module}
                </th>
                <td className="num">
                  {s.n ?? "—"} / {s.planned_n ?? "—"}
                </td>
                <td className="num">{s.dropped?.still_open ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Verdicts({ m1 }: { m1: M1Block }) {
  const vs = m1.verdicts ?? [];
  const rd = m1.read;
  return (
    <div data-testid="m1-verdicts">
      <p style={{ margin: "0 0 var(--s-2)", fontSize: "var(--t-caption)", color: theme.textSecondary }}>
        Read day {rd?.read_day ? rd.read_day : "—"}, frozen {rd?.frozen_at ? fmtDateTime(rd.frozen_at) : "—"}.{" "}
        {rd?.passing?.length ? `${rd.passing.length} of ${m1.m ?? vs.length} modules beat the control (Holm-adjusted).` : "No module beat the control."}{" "}
        Report only: nothing was adopted or changed.
      </p>
      <div style={{ overflowX: "auto" }}>
        <table className="exp-table" data-testid="m1-verdict-table">
          <caption style={{ textAlign: "left", ...muted }}>
            From the frozen read file only. D is the module's mean return per trip minus the control's, in percent points.
          </caption>
          <thead>
            <tr>
              <th scope="col">Module</th>
              <th scope="col">Verdict</th>
              <th scope="col" className="num">Trips</th>
              <th scope="col" className="num">D (pts)</th>
              <th scope="col" className="num">Holm p</th>
            </tr>
          </thead>
          <tbody>
            {vs.map((v: M1Verdict) => (
              <tr key={v.module} data-testid={`m1-verdict-${v.module}`}>
                <th scope="row">{v.module}</th>
                <td title={v.verdict_reason ?? undefined} style={{ color: verdictTone(v.verdict) }}>
                  {v.verdict ? (VERDICT_TEXT[v.verdict] ?? v.verdict) : "—"}
                </td>
                <td className="num">{v.n ?? "—"}</td>
                <td className="num">{v.d_pct == null ? "—" : `${v.d_pct > 0 ? "+" : ""}${fmtNum(v.d_pct, 2)}`}</td>
                <td className="num">{v.p_holm == null ? "—" : fmtNum(v.p_holm, 4)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function M1StudyPanel({ m1 }: { m1: M1Block | null | undefined }) {
  if (!m1) return null; // an older backend, or the route's own fallback (its error notice says why)
  const blinded = m1.blinding?.blinded !== false;
  return (
    <section
      data-testid="m1-panel"
      aria-labelledby="m1-heading"
      style={{ border: `1px solid ${theme.border}`, borderRadius: 8, padding: "var(--s-3)", background: theme.surface, marginBottom: "var(--s-4)" }}
    >
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap" }}>
        <h2 id="m1-heading" style={{ fontSize: "var(--t-subhead)", margin: 0 }}>
          M1: do the signal modules beat a random pick?
        </h2>
        <span className="badge badge-neutral" data-testid="m1-state">
          {STATE_TEXT[m1.read_state] ?? m1.read_state}
        </span>
      </div>
      <p style={{ ...muted, margin: "var(--s-1) 0 var(--s-2)" }}>
        Pre-registered {m1.registered_on ? m1.registered_on : "—"} ({m1.doc_path}): {m1.m ?? "—"} module sleeves
        against {m1.control_id ?? "the random control"}, trips entered from {m1.first_entry_date ? m1.first_entry_date : "—"}.
      </p>
      {blinded && (
        <Notice variant="info" data-testid="m1-blinding-notice" style={{ marginBottom: "var(--s-2)" }}>
          <span>
            {m1.blinding?.note ??
              `Module-sleeve outcomes on this screen cover trips entered on or before ${m1.blinding?.as_of_cutoff ?? "the cutoff"} only; M1's later trips stay hidden until its read is frozen.`}
          </span>
        </Notice>
      )}
      {m1.read_state === "data_unavailable" && (
        <Notice variant="warn" data-testid="m1-unavailable">
          <span>M1's progress could not be read: {m1.read_state_detail ?? "no reason given"}</span>
        </Notice>
      )}
      {m1.read_state === "frozen_unreadable" && (
        <Notice variant="warn" data-testid="m1-frozen-unreadable" style={{ marginBottom: "var(--s-2)" }}>
          <span>
            A read file exists but is not a usable M1 read, so no verdict is shown and the screens stay blinded:{" "}
            {m1.read_state_detail ?? "no reason given"}
          </span>
        </Notice>
      )}
      {m1.read_state === "frozen" ? <Verdicts m1={m1} /> : <Progress m1={m1} />}
    </section>
  );
}
