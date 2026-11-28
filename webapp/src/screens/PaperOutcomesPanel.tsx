import type {
  KellyPace,
  PaperOutcomeModule,
  PaperOutcomeStrategy,
  PaperOutcomesSnapshot,
} from "../api/types";
import { ErrorState, InfoTip, Loading } from "../components/ui";
import { fmtNum, fmtPct, fmtUsd } from "../format";
import { theme } from "../theme";

/**
 * Paper Outcomes -- what each strategy and each signal module actually earned in
 * paper (`GET /strategy/paper-outcomes`, `pilots/paper_outcomes.py`).
 *
 * `*_pct` / `win_rate` arrive as FRACTIONS. A null metric renders "—" with the
 * row's `reason` as its tooltip, never 0 (CONSTRAINT #4). Minimum sample sizes
 * come from the payload's `min_n`, never literals.
 */

const CONTROL_ID = "module/control_random";
const MONO = { textAlign: "right", fontFamily: "monospace" } as const;

const FAMILY_LABEL: Record<string, string> = {
  main_pipeline: "main pipeline",
  module_sleeve: "module sleeve",
  forward_test: "forward test",
  manual: "manual",
  other: "other",
};

export function pctOrDash(v: number | null | undefined, signed = false): string {
  return fmtPct(v, 2, { fromFraction: true, signed });
}

function signColor(v: number | null | undefined): string {
  if (v == null || v === 0) return theme.textPrimary;
  return v > 0 ? theme.growth : theme.decline;
}

/** A metric cell: "—" with the reason as title when the value is null. */
function Cell({
  text,
  value,
  reason,
  colored = false,
}: {
  text: string;
  value: number | null | undefined;
  reason: string | null | undefined;
  colored?: boolean;
}) {
  return (
    <td
      style={{ ...MONO, color: colored ? signColor(value) : undefined }}
      title={value == null ? reason ?? "unavailable" : undefined}
    >
      {text}
    </td>
  );
}

const Section = ({ title, tip, children }: { title: string; tip?: string; children: React.ReactNode }) => (
  <div style={{ marginTop: "var(--s-4)" }}>
    <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", marginBottom: "var(--s-2)" }}>
      <h3 style={{ fontSize: "var(--t-body)", margin: 0, color: theme.textPrimary }}>{title}</h3>
      {tip && (
        <InfoTip triggerClassName="chip" content={tip}>
          ?
        </InfoTip>
      )}
    </div>
    {children}
  </div>
);

function StrategyTable({ rows }: { rows: PaperOutcomeStrategy[] }) {
  if (rows.length === 0) return <div className="empty">No paper trades recorded yet.</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid="paper-outcomes-strategies">
        <thead>
          <tr>
            <th style={{ textAlign: "left" }}>Strategy</th>
            <th style={{ textAlign: "left" }}>Family</th>
            <th style={{ textAlign: "right" }}>Trades/day</th>
            <th style={{ textAlign: "right" }}>Closed</th>
            <th style={{ textAlign: "right" }}>Open</th>
            <th style={{ textAlign: "right" }}>Win rate</th>
            <th style={{ textAlign: "right" }}>Expectancy</th>
            <th style={{ textAlign: "right" }}>Sharpe proxy</th>
            <th style={{ textAlign: "right" }}>Total P&amp;L</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((s) => (
            <tr key={s.strategy_id} data-testid={`paper-outcome-strategy-${s.strategy_id}`}>
              <td style={{ color: theme.textPrimary }}>{s.strategy_id}</td>
              <td style={{ color: theme.textMuted }}>{FAMILY_LABEL[s.family] ?? s.family}</td>
              <Cell text={fmtNum(s.trades_per_day, 2)} value={s.trades_per_day} reason={s.reason} />
              <td style={MONO}>
                {s.n_closed}
                {s.excluded ? (
                  <span
                    data-testid={`paper-outcome-excluded-${s.strategy_id}`}
                    title="Operator-excluded closed trades, left out of every figure in this row"
                    style={{ color: theme.textMuted }}
                  >
                    {` +${s.excluded} excl.`}
                  </span>
                ) : null}
              </td>
              <td style={MONO}>{s.n_open}</td>
              <Cell text={pctOrDash(s.win_rate)} value={s.win_rate} reason={s.reason} />
              <Cell text={pctOrDash(s.expectancy_pct, true)} value={s.expectancy_pct} reason={s.reason} colored />
              <Cell text={fmtNum(s.sharpe_proxy, 2)} value={s.sharpe_proxy} reason={s.reason} />
              <Cell text={fmtUsd(s.total_realized_pnl)} value={s.total_realized_pnl} reason={s.reason} colored />
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** Leaderboard sorted by excess vs the random control (nulls last); control pinned on top. */
export function sortModules(modules: PaperOutcomeModule[]): PaperOutcomeModule[] {
  return [...modules].sort((a, b) => {
    const ea = a.sleeve?.excess_vs_control_pct;
    const eb = b.sleeve?.excess_vs_control_pct;
    if (ea == null && eb == null) return a.module.localeCompare(b.module);
    if (ea == null) return 1;
    if (eb == null) return -1;
    return eb - ea;
  });
}

function ModuleLeaderboard({ modules, strategies }: { modules: PaperOutcomeModule[]; strategies: PaperOutcomeStrategy[] }) {
  const control = strategies.find((s) => s.strategy_id === CONTROL_ID) ?? null;
  const ranked = sortModules(modules);
  if (ranked.length === 0 && !control) return <div className="empty">No module sleeves yet.</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid="paper-outcomes-leaderboard">
        <thead>
          <tr>
            <th style={{ textAlign: "left" }}>Module</th>
            <th style={{ textAlign: "right" }}>Closed</th>
            <th style={{ textAlign: "right" }}>Win rate</th>
            <th style={{ textAlign: "right" }}>Expectancy</th>
            <th style={{ textAlign: "right" }}>Excess vs control</th>
          </tr>
        </thead>
        <tbody>
          {control && (
            <tr data-testid="paper-outcome-control" style={{ background: theme.surface2 }}>
              <td style={{ color: theme.textPrimary }}>
                random control <span style={{ color: theme.textMuted }}>(baseline)</span>
              </td>
              <td style={MONO}>{control.n_closed}</td>
              <Cell text={pctOrDash(control.win_rate)} value={control.win_rate} reason={control.reason} />
              <Cell text={pctOrDash(control.expectancy_pct, true)} value={control.expectancy_pct} reason={control.reason} colored />
              <td style={{ ...MONO, color: theme.textMuted }}>—</td>
            </tr>
          )}
          {ranked.map((m) => {
            const sl = m.sleeve;
            const reason = sl?.reason ?? "no paper sleeve for this module";
            return (
              <tr key={m.module} data-testid={`paper-outcome-module-${m.module}`}>
                <td style={{ color: theme.textPrimary }}>{m.module}</td>
                <td style={MONO}>{sl ? sl.n_closed : "—"}</td>
                <Cell text={pctOrDash(sl?.win_rate)} value={sl?.win_rate} reason={reason} />
                <Cell text={pctOrDash(sl?.expectancy_pct, true)} value={sl?.expectancy_pct} reason={reason} colored />
                <Cell text={pctOrDash(sl?.excess_vs_control_pct, true)} value={sl?.excess_vs_control_pct} reason={reason} colored />
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function AttributionTable({ modules }: { modules: PaperOutcomeModule[] }) {
  if (modules.length === 0) return <div className="empty">No attribution available.</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid="paper-outcomes-attribution">
        <thead>
          <tr>
            <th style={{ textAlign: "left" }}>Module</th>
            <th style={{ textAlign: "right" }}>Scored trades</th>
            <th style={{ textAlign: "right" }}>Rank IC</th>
            <th style={{ textAlign: "right" }}>Top tercile</th>
            <th style={{ textAlign: "right" }}>Bottom tercile</th>
          </tr>
        </thead>
        <tbody>
          {modules.map((m) => {
            const a = m.pipeline_attribution;
            return (
              <tr key={m.module} data-testid={`paper-outcome-attr-${m.module}`}>
                <td style={{ color: theme.textPrimary }}>{m.module}</td>
                <td style={MONO}>{a.n}</td>
                <Cell text={fmtNum(a.spearman_ic, 2)} value={a.spearman_ic} reason={a.reason} colored />
                <Cell text={pctOrDash(a.top_tercile_expectancy_pct, true)} value={a.top_tercile_expectancy_pct} reason={a.reason} colored />
                <Cell text={pctOrDash(a.bottom_tercile_expectancy_pct, true)} value={a.bottom_tercile_expectancy_pct} reason={a.reason} colored />
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/**
 * Kelly sample pace (`kelly_pace`, `sizing/kelly_pace.py`): how many model trades the Kelly
 * sample holds, the minimum (from the backend, never a literal), the pace and the projected
 * date. "unavailable" shows the backend's reason; a date is never invented here.
 */
export function KellyPaceSection({ pace }: { pace: KellyPace | null | undefined }) {
  if (!pace) {
    return (
      <div className="empty" data-testid="kelly-pace-missing">
        Kelly sample pace unavailable.
      </div>
    );
  }
  const known = pace.n_sample != null && pace.kelly_min_trades != null;
  const paceText =
    pace.trades_per_week == null
      ? "—"
      : `${fmtNum(pace.trades_per_week, 2)} / week` +
        (pace.observed_weeks != null ? ` (last ${fmtNum(pace.observed_weeks, 1)} weeks)` : "");
  let eta: string;
  if (pace.status === "projected" && pace.projected_date) eta = `around ${pace.projected_date}`;
  else if (pace.status === "reached") eta = "sample full";
  else eta = "unavailable";
  return (
    <div data-testid="kelly-pace" data-status={pace.status} style={{ fontSize: "var(--t-caption)" }}>
      <table className="table" style={{ width: "100%" }}>
        <tbody>
          <tr>
            <td style={{ color: theme.textMuted }}>Model trades in the Kelly sample</td>
            <td style={MONO} data-testid="kelly-pace-sample">
              {known ? `${pace.n_sample} of ${pace.kelly_min_trades}` : "—"}
              {pace.kelly_sample_start_date ? ` since ${pace.kelly_sample_start_date}` : ""}
            </td>
          </tr>
          <tr>
            <td style={{ color: theme.textMuted }}>Still needed</td>
            <td style={MONO} data-testid="kelly-pace-needed">{pace.trades_needed ?? "—"}</td>
          </tr>
          <tr>
            <td style={{ color: theme.textMuted }}>Closed per week</td>
            <td style={MONO} data-testid="kelly-pace-rate">{paceText}</td>
          </tr>
          <tr>
            <td style={{ color: theme.textMuted }}>Projected full</td>
            <td
              style={{ ...MONO, color: pace.status === "unavailable" ? theme.textMuted : theme.textPrimary }}
              title={pace.reason ?? undefined}
              data-testid="kelly-pace-eta"
            >
              {eta}
            </td>
          </tr>
        </tbody>
      </table>
      {pace.reason && (
        <p style={{ color: theme.textMuted, margin: "var(--s-1) 0 0" }} data-testid="kelly-pace-reason">
          {pace.status === "unavailable" ? "Why no date: " : ""}
          {pace.reason}
        </p>
      )}
    </div>
  );
}

export function PaperOutcomesPanel({
  data,
  loading,
  error,
  status,
  onRetry,
}: {
  data: PaperOutcomesSnapshot | null;
  loading: boolean;
  error: string | null;
  status: number | null;
  onRetry: () => void;
}) {
  return (
    <section
      style={{
        border: `1px solid ${theme.borderStrong}`,
        padding: "var(--s-4)",
        borderRadius: 8,
        marginBottom: "var(--s-4)",
      }}
      data-testid="paper-outcomes-panel"
    >
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", marginBottom: "var(--s-2)" }}>
        <h2 style={{ fontSize: "var(--t-title)", margin: 0, color: theme.textPrimary }}>Paper outcomes</h2>
        <InfoTip
          triggerClassName="chip"
          content="What each strategy and each signal module actually earned in paper trading. Expectancy is the average return per closed trade. Excess vs control is a module sleeve's expectancy minus the random-entry control sleeve's. A metric needs a minimum number of closed trades (shown below); under it the cell is '—' and hovering shows why."
        >
          ?
        </InfoTip>
      </div>
      {loading && !data && <Loading lines={4} />}
      {!loading && error && <ErrorState message={error} status={status} onRetry={onRetry} />}
      {!error && data && (
        <>
          {data.error && (
            <div role="alert" data-testid="paper-outcomes-error" style={{ color: theme.decline, fontSize: "var(--t-caption)" }}>
              {data.error}
            </div>
          )}
          <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: "0 0 var(--s-2)" }}>
            {data.min_n
              ? `Minimum closed trades: ${data.min_n.stats} for win rate and expectancy, ${data.min_n.sharpe} for the Sharpe proxy, ${data.min_n.ic} for rank IC.`
              : "Minimum sample sizes unavailable."}
            {data.since ? ` Since ${data.since}.` : ""}
          </p>
          {!data.error && data.m1_blinding?.blinded && (
            <p
              data-testid="paper-outcomes-m1-blinding"
              style={{ margin: "0 0 var(--s-2)", fontSize: "var(--t-footnote)", color: theme.textMuted }}
            >
              {data.m1_blinding.note ??
                `Module-sleeve figures cover trips entered on or before ${data.m1_blinding.as_of_cutoff ?? "M1's cutoff"} only, until M1's read is frozen.`}
            </p>
          )}
          {!data.error && (
            <>
              <Section title="By strategy">
                <StrategyTable rows={data.strategies} />
              </Section>
              <Section
                title="Module leaderboard"
                tip="Each signal module trades its own paper sleeve. Modules are ranked by expectancy minus the random control's; the control row is the baseline a module must beat."
              >
                <ModuleLeaderboard modules={data.modules} strategies={data.strategies} />
              </Section>
              <Section
                title="Kelly sample pace"
                tip="Kelly sizing stays off until enough of the pipeline's own model trades have closed since the Kelly sample start date. This shows how many there are, how many are still needed, how many close per week lately, and a straight-line date when that pace holds. It ignores the 'since' filter above."
              >
                <KellyPaceSection pace={data.kelly_pace} />
              </Section>
              <Section
                title="Main pipeline attribution"
                tip="How well each module's score predicted the main pipeline's own closed-trade returns: rank IC (Spearman) and the average return of its top vs bottom tercile of scores."
              >
                <AttributionTable modules={data.modules} />
              </Section>
            </>
          )}
        </>
      )}
    </section>
  );
}
