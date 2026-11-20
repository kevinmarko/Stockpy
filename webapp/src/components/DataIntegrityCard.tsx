import { useState, type FormEvent } from "react";
import { api } from "../api/client";
import type { PitAuditMode, PitAuditResponse, PitCoverageResponse } from "../api/types";
import { useApi } from "../hooks/useApi";
import { useMutation } from "../hooks/useMutation";
import { glossaryDef } from "../help/helpContent";
import { fmtDateTime } from "../format";
import { theme } from "../theme";
import { Button, ErrorState, Input, Loading, Notice, StaleDataNotice, Table, Tile } from "./ui";
import { HelpTip } from "./HelpTip";
import { Caption } from "./cockpit/shared";

/** How a verdict is shown. UNVERIFIABLE is "can't verify" — never a pass. An
 * unknown future verdict renders as-is with a neutral badge. */
export function verdictPresentation(verdict: string, error?: string | null): { label: string; cls: string } {
  switch (verdict) {
    case "PASS":
      return { label: "PASS", cls: "badge-good" };
    case "FAIL":
      // FAIL with `error` set is an audit that crashed, not a detected look-ahead.
      if (error) return { label: "Can't verify", cls: "badge-warn" };
      return { label: "FAIL — lookahead", cls: "badge-bad" };
    case "UNVERIFIABLE":
      return { label: "Can't verify", cls: "badge-warn" };
    default:
      return { label: verdict, cls: "badge-neutral" };
  }
}

const count = (v: number | null) => (v == null ? "unknown" : v.toLocaleString("en-US"));

/**
 * DataIntegrityCard — point-in-time (PIT) fundamentals coverage
 * (GET /validation/pit-coverage) plus a one-row audit form
 * (GET /validation/pit-audit). Both are offline reads of the cached
 * fundamentals_history table; nothing here fetches from a vendor.
 *
 * Honesty: an unreadable table shows its reason and no counts (null counts
 * read "unknown", never 0); an UNVERIFIABLE audit reads "Can't verify" and is
 * never styled as a pass; a 422 shows the server's validation message.
 */
export function DataIntegrityCard() {
  const cov = useApi<PitCoverageResponse>(() => api.getPitCoverage(), []);

  return (
    <section className="card card-pad" data-testid="data-integrity-card" style={{ marginBottom: "var(--s-4)" }}>
      <h2 style={{ fontSize: "var(--t-subhead)", margin: "0 0 var(--s-1)", display: "flex", alignItems: "center", gap: "var(--s-1)" }}>
        Data integrity · point-in-time fundamentals
        <HelpTip ariaLabel="What a point-in-time audit checks" content={glossaryDef("point-in-time audit")} />
      </h2>
      <p style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", margin: "0 0 var(--s-3)", lineHeight: 1.5 }}>
        A backtest is only honest if it used fundamentals the market could already see on each day. Rows that carry a
        report date can be checked; rows without one cannot. The audit below compares a cached row's report date with
        the decision date. "Newest row" checks the latest cached row, so a past date can FAIL even when the data held
        back then was fine; "Row on that date" checks the row that was current on the decision date instead.
      </p>

      {cov.stale && <StaleDataNotice cachedAt={cov.cachedAt} onRetry={cov.reload} />}
      {cov.loading && !cov.data ? (
        <Loading lines={1} />
      ) : cov.error || !cov.data ? (
        <ErrorState message={cov.error ?? "No response"} status={cov.status} onRetry={cov.reload} />
      ) : (
        <CoverageSummary d={cov.data} />
      )}

      <PitAuditForm />
    </section>
  );
}

export function CoverageSummary({ d }: { d: PitCoverageResponse }) {
  if (!d.available) {
    return (
      <Notice variant="info" data-testid="pit-coverage-unavailable">
        <span>
          <strong>Coverage not measured.</strong> {d.reason ?? "The backend gave no reason."}
        </span>
      </Notice>
    );
  }
  return (
    <div data-testid="pit-coverage">
      <div className="tiles" style={{ marginBottom: "var(--s-2)" }}>
        <Tile label="Symbols" value={count(d.n_symbols)} />
        <Tile label="Dated rows" value={count(d.rows_with_report_date)} />
        <Tile
          label="Undated rows"
          value={count(d.rows_without_report_date)}
          tone={d.rows_without_report_date != null && d.rows_without_report_date > 0 ? "neg" : undefined}
        />
      </div>
      {d.rows.length === 0 ? (
        <div className="empty" style={{ padding: "var(--s-4)" }}>
          {d.reason ?? "No dated fundamentals rows yet."}
        </div>
      ) : (
        <div style={{ overflowX: "auto", maxHeight: 260, overflowY: "auto" }}>
          <Table style={{ fontSize: "var(--t-caption)" }}>
            <thead>
              <tr>
                <th>Symbol</th>
                <th className="num">Dated rows</th>
                <th>Earliest report</th>
                <th>Latest report</th>
              </tr>
            </thead>
            <tbody>
              {d.rows.map((r, i) => (
                <tr key={r.symbol ?? `row-${i}`} data-testid="pit-coverage-row">
                  <td>{r.symbol ?? "—"}</td>
                  <td className="num">{count(r.pit_rows)}</td>
                  <td>{r.earliest_report_date ?? "—"}</td>
                  <td>{r.latest_report_date ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </Table>
        </div>
      )}
      <Caption>
        {d.source} · read {fmtDateTime(d.generated_at)}
      </Caption>
    </div>
  );
}

const PIT_MODES: { mode: PitAuditMode; label: string }[] = [
  { mode: "latest", label: "Newest row" },
  { mode: "as_of", label: "Row on that date" },
];

function PitAuditForm() {
  const [symbol, setSymbol] = useState("");
  const [date, setDate] = useState("");
  const [mode, setMode] = useState<PitAuditMode>("latest");
  const audit = useMutation((s: string, dt: string, m: PitAuditMode) => api.getPitAudit(s, dt, m));
  const [result, setResult] = useState<PitAuditResponse | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setResult(null);
    const r = await audit.run(symbol, date, mode);
    if (r) setResult(r);
  }

  return (
    <form onSubmit={submit} style={{ marginTop: "var(--s-4)" }} data-testid="pit-audit-form">
      <div style={{ fontSize: "var(--t-label)", fontWeight: 700, marginBottom: "var(--s-2)" }}>Audit one symbol</div>
      <div className="segmented" role="tablist" aria-label="Row to check" style={{ marginBottom: "var(--s-2)" }} data-testid="pit-audit-mode">
        {PIT_MODES.map((m) => (
          <button
            key={m.mode}
            type="button"
            role="tab"
            aria-selected={m.mode === mode}
            className={m.mode === mode ? "on" : ""}
            onClick={() => setMode(m.mode)}
          >
            {m.label}
          </button>
        ))}
      </div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-2)", alignItems: "flex-end" }}>
        <div style={{ flex: "1 1 120px", minWidth: 0 }}>
          <Input label="Symbol" value={symbol} onChange={(e) => setSymbol(e.target.value.toUpperCase())} placeholder="AAPL" />
        </div>
        <div style={{ flex: "1 1 150px", minWidth: 0 }}>
          <Input label="Decision date" value={date} onChange={(e) => setDate(e.target.value)} placeholder="YYYY-MM-DD" />
        </div>
        <Button type="submit" variant="primary" pending={audit.pending} disabled={!symbol.trim() || !date.trim()}>
          Check
        </Button>
      </div>
      {audit.error && (
        <p role="alert" style={{ color: theme.decline, fontSize: "var(--t-caption)", marginTop: "var(--s-2)" }} data-testid="pit-audit-error">
          {audit.error}
        </p>
      )}
      {result && <PitAuditResult r={result} />}
    </form>
  );
}

export function PitAuditResult({ r }: { r: PitAuditResponse }) {
  const v = verdictPresentation(r.verdict, r.error);
  return (
    <div className="card card-pad" style={{ marginTop: "var(--s-3)", background: theme.surface2 }} data-testid="pit-audit-result">
      <div style={{ display: "flex", alignItems: "center", gap: "var(--s-2)", flexWrap: "wrap" }}>
        <span className={`badge ${v.cls}`} data-testid="pit-audit-verdict">
          {v.label}
        </span>
        <span style={{ fontWeight: 700 }}>{r.symbol}</span>
        <span style={{ color: theme.textMuted }}>on {r.decision_date}</span>
      </div>
      <Caption>
        <span data-testid="pit-audit-row">
          {r.mode === "as_of" ? "Row current on that date" : "Newest cached row"}
          {r.row_as_of ? `: checked the row cached on ${r.row_as_of}` : ": no cached row was checked"}
        </span>
      </Caption>
      <p style={{ margin: "var(--s-2) 0 0", fontSize: "var(--t-body)" }}>{r.reason}</p>
      {r.error && (
        <p style={{ margin: "var(--s-1) 0 0", color: theme.textMuted, fontSize: "var(--t-caption)" }}>Error: {r.error}</p>
      )}
      <Caption>
        Report date: {r.report_date ?? "none"}
        {r.report_date_source_key ? ` (from ${r.report_date_source_key})` : ""}
        {r.fields_checked.length > 0 ? ` · fields: ${r.fields_checked.join(", ")}` : ""} · {r.source}
      </Caption>
    </div>
  );
}
