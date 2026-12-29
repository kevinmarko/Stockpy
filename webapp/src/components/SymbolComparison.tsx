import { useMemo, useState } from "react";
import {
  ResponsiveContainer,
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
} from "recharts";
import { api, ApiError } from "../api/client";
import type { Fundamentals, SymbolCompareResponse, UniverseResponse } from "../api/types";
import { useApi } from "../hooks/useApi";
import { ErrorState, Loading, Table,  } from "./ui";
import { Toggle } from "./Toggle";
import { chartAxisLine, chartAxisTick, chartGridProps, chartTooltipStyle } from "./charts";
import { seriesColor, theme } from "../theme";
import { fmtNum, fmtPct } from "../format";
import { shownAction } from "../utils/advice";

// Mirrors the legacy Streamlit Strategy Matrix's hard cap
// (`gui/panels/strategy_matrix.py::_render_symbol_comparison`'s
// `st.multiselect(..., max_selections=3)`) — the endpoint itself accepts up
// to 5 (matching this same screen's Pilot-vs-Pilot selector), but the UI
// keeps the legacy "2-3 recommended" feel rather than inviting a busy,
// hard-to-read 5-column table for a per-symbol comparison. This also happens
// to match SERIES_PALETTE's validated 3-hue cap exactly, so every symbol
// here always gets a distinguishable series color, never a muted fold.
const MAX_SELECTED = 3;
const MIN_SELECTED = 2;
const STORAGE_KEY = "symbol_comparison_selected_symbols";

/**
 * Symbol-vs-symbol comparison — the PWA port of the legacy Strategy Matrix's
 * "Symbol Comparison" section (`gui/panels/strategy_matrix.py:386-462`). Pick
 * 2-3 tracked symbols and see final blended score, action, Kelly Target,
 * conviction, GARCH vol, meta-label composite, and regime multiplier side by
 * side, plus the per-module weighted score-component breakdown as a grouped
 * bar chart — answering "why did A score higher than B" directly in the UI.
 *
 * Lives as its own card on the Compare screen, independent of the Pilot-vs-
 * Pilot comparison above it (different entities, same "pick N and compare"
 * pattern already established there).
 *
 * Honesty (CONSTRAINT #4): a symbol not in the latest snapshot still renders
 * a row (labeled "not tracked"), never silently dropped or hard-failed. Every
 * null numeric leaf renders "—", never a fabricated 0. `meta_label_composite`/
 * `regime_multiplier` are legitimately `null` whenever the strategy engine
 * didn't produce a value for that symbol this cycle — an honest absence, not
 * a bug.
 */
export function SymbolComparison() {
  const [selected, setSelected] = useState<string[]>(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      const parsed = saved ? JSON.parse(saved) : [];
      return Array.isArray(parsed) ? parsed.filter((s) => typeof s === "string") : [];
    } catch {
      return [];
    }
  });

  const universe = useApi<UniverseResponse>(() => api.getUniverse(), []);
  const compare = useApi<SymbolCompareResponse | null>(
    () =>
      selected.length >= MIN_SELECTED
        ? api.getSymbolsCompare(selected)
        : Promise.resolve(null),
    [selected.join(",")]
  );

  // Per-symbol P/E — distinct from the SECTOR-level P/E carried on
  // `compare.data.symbols[].sector_pe` above. Fetched client-side, one call
  // per selected symbol against the already-existing GET
  // /data/fundamentals/{symbol}, AFTER the compare response resolves (never
  // baked into pilots/symbols.py::compare_symbols itself — that reader is
  // persisted-state-only, no live engine imports). One symbol's fetch
  // failing never blanks the others (CONSTRAINT #6) — it's simply omitted,
  // rendering "—" for that symbol's Individual P/E row.
  const fundamentals = useApi<Record<string, Fundamentals>>(
    () =>
      !compare.data
        ? Promise.resolve({})
        : Promise.all(
            selected.map((sym) =>
              api
                .getDataFundamentals(sym)
                .then((f): [string, Fundamentals | null] => [sym, f])
                .catch((e: unknown): [string, Fundamentals | null] => {
                  // One symbol's fetch failing must never blank the others
                  // (CONSTRAINT #6) -- but a 404 ("no fundamentals coverage
                  // for this symbol", the honest/expected case) is a
                  // materially different situation from a genuine fetch
                  // failure (network error, 5xx, timeout). Both still render
                  // "—" for this row (matching this codebase's
                  // convention of never distinguishing "unavailable" from
                  // "not computed" in the UI itself), but a real failure is
                  // logged so it's visible in devtools rather than silently
                  // indistinguishable from an honest absence.
                  if (!(e instanceof ApiError) || e.status !== 404) {
                    console.warn(`getDataFundamentals(${sym}) failed:`, e);
                  }
                  return [sym, null];
                })
            )
          ).then((entries) =>
            Object.fromEntries(
              entries.filter((e): e is [string, Fundamentals] => e[1] != null)
            )
          ),
    [selected.join(","), compare.data]
  );

  const persistSelection = (next: string[]) => {
    setSelected(next);
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch {
      /* localStorage unavailable — selection still works for this session */
    }
  };

  const toggleSelect = (symbol: string) => {
    const next = selected.includes(symbol)
      ? selected.filter((s) => s !== symbol)
      : selected.length >= MAX_SELECTED
        ? selected
        : [...selected, symbol];
    persistSelection(next);
  };

  const clearAll = () => persistSelection([]);

  // "Suggest peers for {symbol}" — an on-demand FMP peer-group lookup
  // (GET /data/peers/{symbol}, settings.FMP_PEERS_ENABLED) for the first
  // selected symbol, adding as many returned peers as fit under
  // MAX_SELECTED — never erroring when the full peer list would overflow
  // the cap, it just adds what fits (CONSTRAINT #6-flavored UX: a partial
  // result is still a useful result).
  const [peersLoading, setPeersLoading] = useState(false);
  const [peersNote, setPeersNote] = useState<string | null>(null);
  const suggestPeersFor = selected[0];

  const handleSuggestPeers = async () => {
    if (!suggestPeersFor) return;
    setPeersLoading(true);
    setPeersNote(null);
    try {
      const result = await api.getPeers(suggestPeersFor);
      const room = MAX_SELECTED - selected.length;
      const candidates = result.peers.filter((p) => !selected.includes(p));
      if (candidates.length === 0) {
        setPeersNote(result.reason ?? `No new peers found for ${suggestPeersFor}.`);
        return;
      }
      if (room <= 0) {
        setPeersNote(`Selection is full (max ${MAX_SELECTED}) — remove a symbol to add a peer.`);
        return;
      }
      persistSelection([...selected, ...candidates.slice(0, room)]);
    } catch (e) {
      setPeersNote(e instanceof Error ? e.message : "Failed to fetch peers.");
    } finally {
      setPeersLoading(false);
    }
  };

  // Chart series: only FOUND symbols with a real score-component breakdown —
  // a "not tracked" symbol is never drawn as a phantom all-zero bar series.
  const chartSymbols = useMemo(
    () => (compare.data?.symbols ?? []).filter((s) => s.found && s.score_components),
    [compare.data]
  );
  const chartData = useMemo(() => {
    if (!compare.data || chartSymbols.length === 0) return [];
    return compare.data.modules.map((mod) => {
      const row: Record<string, string | number> = { module: mod };
      chartSymbols.forEach((s) => {
        const v = s.score_components?.[mod];
        if (v !== undefined) row[s.symbol] = v;
      });
      return row;
    });
  }, [compare.data, chartSymbols]);

  const notTracked = (compare.data?.symbols ?? []).filter((s) => !s.found);

  return (
    <section className="card card-pad" style={{ marginBottom: "var(--s-4)" }} data-testid="symbol-comparison">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "var(--s-1)" }}>
        <h2 style={{ fontSize: "var(--t-input)", margin: 0 }}>Symbol Comparison</h2>
        {selected.length > 0 && (
          <button className="btn btn-neutral" onClick={clearAll} style={{ fontSize: "var(--t-caption)", padding: "var(--s-1) var(--s-2)" }}>
            Clear All
          </button>
        )}
      </div>
      <p style={{ margin: "0 0 var(--s-3)", fontSize: "var(--t-body)", color: theme.textMuted }}>
        Pick {MIN_SELECTED}-{MAX_SELECTED} tracked symbols to see score, sizing, and
        volatility side by side.
      </p>

      {universe.loading ? (
        <Loading lines={1} />
      ) : universe.error || !universe.data ? (
        <ErrorState message={universe.error ?? "No data"} status={universe.status} onRetry={universe.reload} />
      ) : universe.data.symbols.length === 0 ? (
        <div className="empty" data-testid="symbol-comparison-empty-universe">
          No tracked symbols yet — run the pipeline to populate the universe.
        </div>
      ) : (
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-2-5)", marginBottom: "var(--s-4)" }}>
          {universe.data.symbols.map((row) => {
            const checked = selected.includes(row.symbol);
            const disabled = !checked && selected.length >= MAX_SELECTED;
            return (
              <div
                key={row.symbol}
                style={{
                  display: "flex",
                  alignItems: "center",
                  background: checked ? theme.surface3 : theme.surface2,
                  padding: "var(--s-1-5) var(--s-3)",
                  borderRadius: 20,
                  border: `1px solid ${checked ? theme.accent : theme.border}`,
                  opacity: disabled ? 0.5 : 1,
                }}
              >
                <Toggle
                  label={row.symbol}
                  checked={checked}
                  onChange={() => toggleSelect(row.symbol)}
                  disabled={disabled}
                  dataTestId={`symbol-comparison-checkbox-${row.symbol}`}
                />
              </div>
            );
          })}
        </div>
      )}

      {suggestPeersFor && (
        <div style={{ display: "flex", alignItems: "center", gap: "var(--s-2)", marginBottom: "var(--s-4)" }}>
          <button
            className="btn btn-neutral"
            data-testid="suggest-peers-button"
            onClick={handleSuggestPeers}
            disabled={peersLoading}
            style={{ fontSize: "var(--t-caption)", padding: "var(--s-1) var(--s-2-5)" }}
          >
            {peersLoading ? "Finding peers…" : `Suggest peers for ${suggestPeersFor}`}
          </button>
          {peersNote && (
            <span data-testid="suggest-peers-note" style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>
              {peersNote}
            </span>
          )}
        </div>
      )}

      {selected.length < MIN_SELECTED ? (
        <div className="empty" data-testid="symbol-comparison-select-more" style={{ padding: "var(--s-6)" }}>
          Select at least {MIN_SELECTED} symbols above to compare.
        </div>
      ) : compare.loading ? (
        <Loading lines={3} />
      ) : compare.error || !compare.data ? (
        <ErrorState message={compare.error ?? "No data"} status={compare.status} onRetry={compare.reload} />
      ) : (
        <>
          <div style={{ overflowX: "auto" }}>
            <Table>
              <thead>
                <tr>
                  <th>Metric</th>
                  {compare.data.symbols.map((s) => (
                    <th key={s.symbol} style={{ color: theme.accent }}>
                      {s.symbol}
                      {!s.found && (
                        <span style={{ display: "block", fontSize: 10, color: theme.textMuted, fontWeight: 400 }}>
                          not tracked
                        </span>
                      )}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td style={{ fontWeight: 700 }}>Final Score</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">{fmtNum(s.score, 1)}</td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Action</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol}>{shownAction(s) ?? "—"}</td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Kelly Target</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">
                      {fmtPct(s.kelly_target, 1, { fromFraction: true })}
                    </td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Conviction</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">
                      {fmtPct(s.conviction, 0, { fromFraction: true })}
                    </td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>GARCH Vol</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">{fmtNum(s.garch_vol, 3)}</td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Meta-Label Composite</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">
                      {fmtNum(s.meta_label_composite, 2)}
                    </td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Regime Multiplier</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">
                      {fmtNum(s.regime_multiplier, 2)}
                    </td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Sector</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol}>{s.sector ?? "—"}</td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Sector P/E</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">{fmtNum(s.sector_pe, 1)}</td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Sector 1D Chg</td>
                  {compare.data.symbols.map((s) => (
                    <td
                      key={s.symbol}
                      className="num"
                      style={{
                        color:
                          s.sector_change_pct == null
                            ? undefined
                            : s.sector_change_pct >= 0
                              ? theme.growth
                              : theme.decline,
                      }}
                    >
                      {fmtPct(s.sector_change_pct, 2, { fromFraction: true, signed: true })}
                    </td>
                  ))}
                </tr>
                <tr>
                  <td style={{ fontWeight: 700 }}>Individual P/E</td>
                  {compare.data.symbols.map((s) => (
                    <td key={s.symbol} className="num">
                      {fundamentals.loading
                        ? "…"
                        : fmtNum(
                            typeof fundamentals.data?.[s.symbol]?.trailingPE === "number"
                              ? (fundamentals.data![s.symbol]!.trailingPE as number)
                              : null,
                            1
                          )}
                    </td>
                  ))}
                </tr>
              </tbody>
            </Table>
          </div>

          {notTracked.length > 0 && (
            <div
              data-testid="symbol-comparison-not-tracked-note"
              className="empty"
              style={{ marginTop: "var(--s-3)", padding: "var(--s-3)", background: "var(--surface-2)", borderRadius: "var(--r-md)", fontSize: "var(--t-body)" }}
            >
              Not tracked in the latest snapshot: {notTracked.map((s) => s.symbol).join(", ")}.
            </div>
          )}

          <h3 style={{ fontSize: "var(--t-callout)", margin: "var(--s-4) 0 var(--s-2)" }}>Score-component breakdown</h3>
          {chartData.length === 0 ? (
            <div className="empty" data-testid="symbol-comparison-no-components" style={{ padding: "var(--s-6)" }}>
              No score-component breakdown available for the selected symbols this cycle.
            </div>
          ) : (
            <div style={{ height: 260 }} data-testid="symbol-comparison-chart">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={chartData} margin={{ top: 5, right: 10, left: -10, bottom: 5 }}>
                  <CartesianGrid {...chartGridProps} />
                  <XAxis
                    dataKey="module"
                    tick={chartAxisTick}
                    {...chartAxisLine}
                    angle={-30}
                    textAnchor="end"
                    height={60}
                  />
                  <YAxis tick={chartAxisTick} {...chartAxisLine} />
                  <Tooltip
                    contentStyle={chartTooltipStyle}
                    labelStyle={{ color: theme.textSecondary, fontSize: "var(--t-micro)" }}
                    itemStyle={{ fontSize: "var(--t-micro)" }}
                  />
                  <Legend wrapperStyle={{ fontSize: "var(--t-micro)" }} />
                  {chartSymbols.map((s, index) => (
                    <Bar key={s.symbol} dataKey={s.symbol} fill={seriesColor(index)} />
                  ))}
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}
        </>
      )}
    </section>
  );
}
