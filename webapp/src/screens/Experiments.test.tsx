/**
 * Experiments.test.tsx — the leaderboard, its honesty branches, the table semantics and the
 * sleeve drawer (native <dialog>: open, accessible name, close, focus restore).
 *
 * jsdom has no showModal/close, so they are stubbed here (not in shared setup). Child fetches
 * (detail, the sleeve_ic diagnostic) are stubbed up front so the screen never races the mock
 * client's artificial delay.
 */
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { experimentRowOnLedger, Experiments, ledgerFilters, ledgerLabel } from "./Experiments";
import { buildEdgeChecks } from "../components/SleeveDetailDrawer";
import { api } from "../api/client";
import {
  MOCK_DIAGNOSTICS,
  MOCK_DIAGNOSTIC_SLEEVE_IC_WITHHELD,
  MOCK_EXPERIMENTS,
  MOCK_EXPERIMENTS_EMPTY,
  MOCK_EXPERIMENTS_LEDGER_STATES,
  MOCK_EXPERIMENTS_M1_FROZEN,
  MOCK_EXPERIMENT_DETAILS,
  MOCK_M1_FROZEN_UNREADABLE,
  MOCK_M1_UNAVAILABLE,
  MOCK_TESTING_HEALTH,
} from "../api/mock";
import type { ExperimentDetail, ExperimentsSnapshot } from "../api/types";

const showModal = vi.fn(function (this: HTMLDialogElement) {
  this.open = true;
});
const close = vi.fn(function (this: HTMLDialogElement) {
  this.open = false;
});

function stubApi(snapshot: ExperimentsSnapshot = MOCK_EXPERIMENTS) {
  vi.spyOn(api, "getExperiments").mockResolvedValue(snapshot);
  vi.spyOn(api, "getExperimentDetail").mockImplementation(async (id: string) => {
    const d = MOCK_EXPERIMENT_DETAILS[id];
    if (!d) throw new Error("no detail fixture");
    return d;
  });
  vi.spyOn(api, "getDiagnostic").mockImplementation(async (id: string) => MOCK_DIAGNOSTICS[id]);
}

function renderScreen() {
  return render(
    <MemoryRouter>
      <Experiments />
    </MemoryRouter>
  );
}

beforeEach(() => {
  // The testing health strip fetches on its own: stub it so its tiles are present from the first
  // render (never a 260 ms mock-delay arrival mid-test; webapp-test-flake-fix skill).
  vi.spyOn(api, "getTestingHealth").mockResolvedValue(MOCK_TESTING_HEALTH);
  HTMLDialogElement.prototype.showModal = showModal as unknown as HTMLDialogElement["showModal"];
  HTMLDialogElement.prototype.close = close as unknown as HTMLDialogElement["close"];
  showModal.mockClear();
  close.mockClear();
});
afterEach(() => vi.restoreAllMocks());

describe("Experiments leaderboard", () => {
  it("is a real table with caption, column scopes and row headers inside a focusable labelled region", async () => {
    stubApi();
    renderScreen();
    const region = await screen.findByTestId("experiments-table-region");
    expect(region).toHaveAttribute("role", "region");
    expect(region).toHaveAttribute("tabindex", "0");
    const table = screen.getByTestId("experiments-table");
    const caption = table.querySelector("caption")!;
    expect(caption.id).toBeTruthy();
    expect(region.getAttribute("aria-labelledby")).toBe(caption.id);
    const colHeaders = table.querySelectorAll("thead th");
    expect(colHeaders.length).toBe(8);
    colHeaders.forEach((th) => expect(th).toHaveAttribute("scope", "col"));
    const rowHeader = screen.getByTestId("row-module/momentum").querySelector("th")!;
    expect(rowHeader).toHaveAttribute("scope", "row");
    expect(within(rowHeader).getByTestId("open-module/momentum").tagName).toBe("BUTTON");
  });

  it("groups rows by family", async () => {
    stubApi();
    renderScreen();
    await screen.findByTestId("experiments-table");
    for (const f of ["main_pipeline", "module_sleeve", "forward_test", "rule_arm", "shadow_arm", "lab"]) {
      expect(screen.getByTestId(`family-${f}`)).toBeInTheDocument();
    }
    expect(within(screen.getByTestId("family-module_sleeve")).getByTestId("row-module/value")).toBeInTheDocument();
  });

  it("renders a row with no registered minimum honestly: dashes, the unit and the reason, no runway bar", async () => {
    stubApi();
    renderScreen();
    const row = await screen.findByTestId("row-rulearm/s3_entry_cap/arm_b");
    expect(row).toHaveTextContent("9 / — days");
    expect(row.querySelectorAll("td.num")[0].getAttribute("title")).toContain("registers no per-arm planned sample");
    expect(within(row).getAllByText("—").length).toBeGreaterThanOrEqual(3); // expectancy, vs control, sharpe
    expect(screen.queryByTestId("runway-bar-rulearm/s3_entry_cap/arm_b")).toBeNull();
    expect(screen.getByTestId("runway-none-rulearm/s3_entry_cap/arm_b")).toBeInTheDocument();
  });

  it("shows a collecting rule arm as counts only: planned entries, no progress, metrics as dashes with the reason on hover", async () => {
    stubApi();
    renderScreen();
    const row = await screen.findByTestId("row-rulearm/s2_exit/trailing");
    expect(row).toHaveTextContent("9 / 100 entries");
    expect(screen.queryByTestId("runway-bar-rulearm/s2_exit/trailing")).toBeNull();
    const tds = row.querySelectorAll("td.num");
    expect(tds[1]).toHaveTextContent("—"); // expectancy
    expect(tds[1].getAttribute("title")).toContain("until the study's read is frozen");
    expect(tds[2].getAttribute("title")).toContain("frozen"); // vs control
  });

  it("shows a measured rate as a percentage of a fraction and a null one as a dash", async () => {
    stubApi();
    renderScreen();
    const momentum = await screen.findByTestId("row-module/momentum");
    expect(momentum).toHaveTextContent("+0.90%"); // 0.009
    expect(momentum).toHaveTextContent("+0.40%"); // excess 0.004
    const value = screen.getByTestId("row-module/value");
    expect(value).not.toHaveTextContent("0.00%");
    expect(value).not.toHaveTextContent("NaN");
  });

  it("draws a native progress bar only where progress is known, capped at 1, with an accessible label", async () => {
    stubApi();
    renderScreen();
    const bar = await screen.findByTestId("runway-bar-module/momentum");
    expect(bar.tagName).toBe("PROGRESS");
    expect(bar).toHaveAttribute("max", "1");
    expect(bar).toHaveAttribute("value", "1");
    const labelId = bar.getAttribute("aria-labelledby")!;
    expect(document.getElementById(labelId)).toHaveTextContent("module/momentum");
    // unit is entries, not trades: no progress, no bar.
    expect(screen.queryByTestId("runway-bar-rulearm/s3_entry_cap/arm_b")).toBeNull();
  });

  it("badges statuses with a glyph and text, including adopted, rolled back, control and unavailable", async () => {
    stubApi();
    renderScreen();
    await screen.findByTestId("experiments-table");
    expect(screen.getByTestId("row-rulearm/s3_entry_cap/arm_c")).toHaveTextContent("●Adopted");
    expect(screen.getByTestId("row-rulearm/s3_entry_cap/arm_d")).toHaveTextContent("▲Rolled back");
    expect(screen.getByTestId("row-module/control_random")).toHaveTextContent("●Control");
    expect(screen.getByTestId("row-forward_test/spy_timing/vol_target")).toHaveTextContent("▲Unavailable");
    expect(screen.getByTestId("row-lab/l1_momentum/managed")).toHaveTextContent("▲Not started");
    // unmeasured counts are dashes, not zeros
    expect(screen.getByTestId("row-forward_test/spy_timing/vol_target")).toHaveTextContent("— / —");
  });

  it("states that the lab ledger is separate and not started, and lists failed sources", async () => {
    stubApi();
    renderScreen();
    const notice = await screen.findByTestId("lab-ledger-notice");
    expect(notice).toHaveTextContent("separate paper ledger");
    expect(notice).toHaveTextContent("not running yet");
    const src = screen.getByTestId("experiments-source-notice");
    expect(within(src).getByTestId("source-failed-rule_studies")).toHaveTextContent("pilots.rule_studies");
    expect(screen.queryByTestId("source-failed-paper_outcomes")).toBeNull();
  });

  it("summary tiles: track record with the Kelly date, live sleeves, decided reads, control count, adoptions", async () => {
    stubApi();
    renderScreen();
    await screen.findByTestId("experiments-tiles");
    expect(screen.getByTestId("tile-track-record")).toHaveTextContent("38 / 50");
    expect(screen.getByTestId("tile-track-record")).toHaveTextContent("Kelly sample projected");
    expect(screen.getByTestId("tile-live-sleeves")).toHaveTextContent("module");
    expect(screen.getByTestId("tile-decided")).toHaveTextContent("2"); // distinct studies: s3_entry_cap and s1_exit_timing
    expect(screen.getByTestId("tile-beating")).toHaveTextContent("1 of 2"); // momentum beats; quality does not; value unmeasured
    expect(screen.getByTestId("tile-adoptions")).toHaveTextContent("1");
    expect(screen.getByTestId("tile-adoptions")).toHaveTextContent("1 rolled back");
  });

  it("filters by ledger", async () => {
    stubApi();
    renderScreen();
    await screen.findByTestId("experiments-table");
    fireEvent.click(screen.getByTestId("ledger-filter-lab"));
    expect(screen.getByTestId("row-lab/l1_momentum/managed")).toBeInTheDocument();
    expect(screen.queryByTestId("row-module/momentum")).toBeNull();
    fireEvent.click(screen.getByTestId("ledger-filter-shadow"));
    expect(screen.getByTestId("row-shadow/s1_exit_timing/arm_a")).toBeInTheDocument();
    expect(screen.queryByTestId("row-lab/l1_momentum/managed")).toBeNull();
  });

  it("shows the basis note as a caption", async () => {
    stubApi();
    renderScreen();
    expect(await screen.findByTestId("experiments-basis-note")).toHaveTextContent("partial closes of one position count as one trade");
  });

  it("renders an honest empty state with dashes when nothing could be read", async () => {
    stubApi(MOCK_EXPERIMENTS_EMPTY);
    renderScreen();
    expect(await screen.findByTestId("experiments-empty")).toHaveTextContent("No experiments to show");
    expect(screen.getByTestId("tile-track-record")).toHaveTextContent("—");
    expect(screen.getByTestId("tile-track-record")).toHaveTextContent("Readiness is unavailable.");
    expect(screen.getByTestId("tile-beating")).toHaveTextContent("—");
    expect(screen.getByTestId("experiments-source-notice")).toHaveTextContent("paper outcomes unavailable");
  });
});

describe("Sleeve detail drawer", () => {
  it("opens as a native modal dialog with no role/aria-modal, named by its heading", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/momentum"));
    const dlg = await screen.findByTestId("sleeve-drawer");
    expect(showModal).toHaveBeenCalledTimes(1);
    expect(dlg.tagName).toBe("DIALOG");
    expect(dlg).not.toHaveAttribute("role");
    expect(dlg).not.toHaveAttribute("aria-modal");
    expect(dlg).toHaveAttribute("closedby", "any");
    const heading = document.getElementById(dlg.getAttribute("aria-labelledby")!);
    expect(heading).toHaveTextContent("module/momentum");
  });

  it("closes from the Close button and restores focus to the row button", async () => {
    stubApi();
    renderScreen();
    const trigger = await screen.findByTestId("open-module/momentum");
    trigger.focus();
    fireEvent.click(trigger);
    await screen.findByTestId("sleeve-drawer");
    fireEvent.click(screen.getByTestId("sleeve-drawer-close"));
    expect(close).toHaveBeenCalled();
    expect(screen.queryByTestId("sleeve-drawer")).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it("syncs state on the dialog's close event (after Escape) and restores focus; cancel alone does not unmount it", async () => {
    stubApi();
    renderScreen();
    const trigger = await screen.findByTestId("open-module/value");
    fireEvent.click(trigger);
    const dlg = await screen.findByTestId("sleeve-drawer");
    fireEvent(dlg, new Event("cancel"));
    expect(screen.getByTestId("sleeve-drawer")).toBeInTheDocument();
    fireEvent(dlg, new Event("close"));
    await waitFor(() => expect(screen.queryByTestId("sleeve-drawer")).toBeNull());
    expect(document.activeElement).toBe(trigger);
  });

  it("closes on a backdrop click", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/momentum"));
    const dlg = await screen.findByTestId("sleeve-drawer");
    fireEvent.click(dlg);
    expect(screen.queryByTestId("sleeve-drawer")).toBeNull();
  });

  it("shows key tiles, the checklist (sample, IC agreement), fill realism with impact as a dash and trades", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/momentum"));
    await screen.findByTestId("sleeve-trades-table");
    expect(screen.getByTestId("sleeve-key-tiles")).toHaveTextContent("58.0%");
    expect(screen.getByTestId("edge-glyph-sample")).toHaveTextContent("●");
    expect(screen.getByTestId("edge-check-independence")).toHaveTextContent("measured for the main pipeline only");
    expect(screen.getByTestId("edge-glyph-independence")).toHaveTextContent("—");
    await waitFor(() => expect(screen.getByTestId("edge-glyph-ic")).toHaveTextContent("●"));
    expect(screen.getByTestId("edge-check-backtest")).toHaveTextContent("forward tests only");
    expect(screen.getByTestId("fill-partial")).toHaveTextContent("1 of 62 orders");
    expect(screen.getByTestId("fill-impact")).toHaveTextContent("3.2 bps (notional-weighted, 41 of 62 orders measured)");
    expect(screen.getByTestId("fill-adv-participation")).toHaveTextContent("0.41% of ADV (median order)");
    const trades = screen.getByTestId("sleeve-trades-table");
    expect(within(trades).getAllByText("NVDA").length).toBeGreaterThan(0);
    expect(within(trades).getAllByText("—").length).toBeGreaterThan(0); // null partial_close / exit_session
  });

  it("flags a module whose IC and sleeve disagree", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/quality"));
    await waitFor(() => expect(screen.getByTestId("edge-glyph-ic")).toHaveTextContent("▲"));
    expect(screen.getByTestId("edge-check-ic")).toHaveTextContent("ic_positive_sleeve_losing");
  });

  it("reports unmeasurable IC for a module with too few days", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/value"));
    await waitFor(() => expect(screen.getByTestId("edge-check-ic")).toHaveTextContent("6 IC days"));
    expect(screen.getByTestId("edge-glyph-ic")).toHaveTextContent("—");
  });

  it("measures independence and the backtest comparison where they apply", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-main_pipeline"));
    await waitFor(() => expect(screen.getByTestId("edge-check-independence")).toHaveTextContent("24 effective of 38"));
    expect(screen.getByTestId("edge-glyph-independence")).toHaveTextContent("▲"); // 24 < target 50
  });

  it("compares paper with backtest for a forward test", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-forward_test/spy_timing/trend_filter"));
    await waitFor(() => expect(screen.getByTestId("edge-check-backtest")).toHaveTextContent("backtest 1.10"));
    expect(screen.getByTestId("edge-glyph-backtest")).toHaveTextContent("▲"); // paper 0.70 < 1.10
  });

  it("renders an unavailable detail honestly: reason, no chart, dashes", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-forward_test/spy_timing/vol_target"));
    expect(await screen.findByTestId("sleeve-detail-unavailable")).toHaveTextContent("Unknown sleeve or its closed trades");
    expect(screen.getByTestId("sleeve-equity-empty")).toHaveTextContent("No curve");
    expect(screen.queryByTestId("sleeve-equity-chart")).toBeNull();
    expect(screen.getByTestId("fill-impact")).toHaveTextContent("—");
  });

  it("explains a hidden arm with the no-peek reason rather than drawing an empty curve or saying no trades", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-rulearm/s2_exit/trailing"));
    expect(await screen.findByTestId("sleeve-hidden-notice")).toHaveTextContent("pre-registered read");
    expect(screen.queryByText("No closed trades yet.")).toBeNull();
  });

  it("links rule arms to Rule Tests and not other families", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-rulearm/s2_exit/trailing"));
    const link = await screen.findByTestId("sleeve-rule-tests-link");
    expect(link).toHaveAttribute("href", "/strategies/rule-tests");
  });

  it("shows the control-curve reason for a rule arm, and the reason for shadow and main detail", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-rulearm/s2_exit/trailing"));
    expect(await screen.findByTestId("sleeve-hidden-notice")).toHaveTextContent("no-peeking rule");
    expect(screen.queryByTestId("sleeve-equity-section")).toBeNull();
    expect(screen.queryByTestId("sleeve-equity-empty")).toBeNull();
    fireEvent.click(screen.getByTestId("sleeve-drawer-close"));
    fireEvent.click(screen.getByTestId("open-shadow/s1_exit_timing/arm_a"));
    expect(await screen.findByTestId("sleeve-hidden-notice")).toHaveTextContent("Shadow legs are virtual");
    fireEvent.click(screen.getByTestId("sleeve-drawer-close"));
    fireEvent.click(screen.getByTestId("open-lab/l1_momentum/managed"));
    expect(await screen.findByTestId("sleeve-hidden-notice")).toHaveTextContent("lab_README.md");
    fireEvent.click(screen.getByTestId("sleeve-drawer-close"));
    fireEvent.click(screen.getByTestId("open-main_pipeline"));
    expect(await screen.findByTestId("sleeve-detail-reason")).toHaveTextContent("Operator-excluded trades");
  });

  it("lab rows show counts only, with the no-peek reason on the metrics", async () => {
    stubApi();
    renderScreen();
    const row = await screen.findByTestId("row-lab/l1_momentum/managed");
    const tds = row.querySelectorAll("td.num");
    expect(tds[1]).toHaveTextContent("—");
    expect(tds[1].getAttribute("title")).toContain("no-peeking rule");
  });

  it("mentions trades left out of the curve", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/momentum"));
    expect(await screen.findByTestId("sleeve-curve-skipped")).toHaveTextContent("2 closed trades left out");
  });

  it("renders a null open count as a dash", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-forward_test/spy_timing/trend_filter"));
    expect(await screen.findByTestId("sleeve-key-tiles")).toHaveTextContent("Open—");
  });

  it("labels a stats-minimum-reached sleeve Ready, never Decided", async () => {
    stubApi();
    renderScreen();
    const row = await screen.findByTestId("row-module/momentum");
    expect(row).toHaveTextContent("●Ready");
    expect(row).not.toHaveTextContent("Decided");
  });

  it("an error loading detail does not blank the drawer", async () => {
    stubApi();
    vi.spyOn(api, "getExperimentDetail").mockRejectedValue(new Error("boom"));
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/momentum"));
    expect(await screen.findByTestId("sleeve-detail-error")).toHaveTextContent("boom");
    expect(screen.getByTestId("sleeve-key-tiles")).toBeInTheDocument();
  });
});

describe("buildEdgeChecks", () => {
  const row = MOCK_EXPERIMENTS.rows.find((r) => r.sleeve_id === "rulearm/s2_exit/trailing")!;
  const noIc = { card: null, error: null, loading: false };

  it("never invents a sample verdict when no minimum is registered", () => {
    const none = MOCK_EXPERIMENTS.rows.find((r) => r.sleeve_id === "rulearm/s3_entry_cap/arm_b")!;
    const [sample] = buildEdgeChecks(none, null, noIc);
    expect(sample.glyph).toBe("—");
    expect(sample.text).toContain("registers no per-arm planned sample");
  });

  it("does not compare trades with a different unit", () => {
    const [sample] = buildEdgeChecks(row, null, noIc);
    expect(sample.glyph).toBe("—");
    expect(sample.text).toContain("not the same unit");
  });

  it("leaves independence unmeasured for the main pipeline when the reason is given", () => {
    const main = MOCK_EXPERIMENTS.rows.find((r) => r.sleeve_id === "main_pipeline")!;
    const detail: ExperimentDetail = {
      ...MOCK_EXPERIMENT_DETAILS.main_pipeline,
      independence: { effective_n: null, n: null, reason: "clustering needs at least 2 trades" },
    };
    const ind = buildEdgeChecks(main, detail, noIc).find((c) => c.key === "independence")!;
    expect(ind.glyph).toBe("—");
    expect(ind.text).toContain("clustering needs");
  });
});

describe("Experiments: whole-route fallback, ledger states and tile counting", () => {
  it("renders the whole-route error as a warn notice", async () => {
    stubApi(MOCK_EXPERIMENTS_EMPTY);
    renderScreen();
    const n = await screen.findByTestId("experiments-error-notice");
    expect(n).toHaveTextContent("database is locked");
    expect(n).toHaveTextContent("nothing below is complete");
  });

  it("names the main and shadow ledger reasons when they are unavailable, and no lab notice for an unavailable lab", async () => {
    stubApi(MOCK_EXPERIMENTS_EMPTY);
    renderScreen();
    expect(await screen.findByTestId("ledger-unavailable-main")).toHaveTextContent("paper ledger unreadable");
    expect(screen.getByTestId("ledger-unavailable-shadow")).toHaveTextContent("shadow ledger unreadable");
    expect(screen.queryByTestId("lab-ledger-notice")).toBeNull();
    expect(screen.queryByTestId("lab-ledger-note")).toBeNull();
  });

  it("an unknown lab start (started: null) is not reported as 'not started'", async () => {
    stubApi(MOCK_EXPERIMENTS_LEDGER_STATES);
    renderScreen();
    const notice = await screen.findByTestId("lab-ledger-notice");
    expect(notice).toHaveTextContent("unknown");
    expect(notice).not.toHaveTextContent("has not started");
    expect(screen.queryByTestId("experiments-error-notice")).toBeNull();
  });

  it("the healthy snapshot shows no error or unavailable-ledger notice", async () => {
    stubApi();
    renderScreen();
    await screen.findByTestId("experiments-tiles");
    expect(screen.queryByTestId("experiments-error-notice")).toBeNull();
    expect(screen.queryByTestId("ledger-unavailable-main")).toBeNull();
  });

  it("counts one adoption/rollback per (group, arm) although the rulearm/ and shadow/ rows both carry it", async () => {
    stubApi();
    renderScreen();
    await screen.findByTestId("experiments-tiles");
    // The fixture holds rulearm/ + shadow/ rows for arm_c (adopted) and arm_d (rolled back).
    expect(MOCK_EXPERIMENTS.rows.filter((r) => r.status === "adopted")).toHaveLength(2);
    expect(MOCK_EXPERIMENTS.rows.filter((r) => r.status === "rolled_back")).toHaveLength(2);
    const t = screen.getByTestId("tile-adoptions");
    expect(t).toHaveTextContent("Adoptions");
    expect(t.querySelector(".tile-value")).toHaveTextContent(/^1$/);
    expect(t).toHaveTextContent("1 rolled back");
  });

  it("'Reads decided' counts distinct studies, with the frozen-read caption", async () => {
    stubApi();
    renderScreen();
    const t = await screen.findByTestId("tile-decided");
    // s3_entry_cap (4 rows) and s1_exit_timing (1 row) are two studies.
    expect(t.querySelector(".tile-value")).toHaveTextContent(/^2$/);
    expect(t).toHaveTextContent("Studies with a frozen pre-registered read");
  });

  it("paper-sleeve tile excludes controls and shadow rows", async () => {
    stubApi();
    renderScreen();
    const t = await screen.findByTestId("tile-live-sleeves");
    expect(t).toHaveTextContent("Paper sleeves (ex. controls)");
    const expected = MOCK_EXPERIMENTS.rows.filter(
      (r) =>
        r.family !== "main_pipeline" &&
        r.family !== "shadow_arm" &&
        r.status !== "control" &&
        r.status !== "not_started" &&
        r.status !== "unavailable"
    ).length;
    expect(t.querySelector(".tile-value")).toHaveTextContent(new RegExp(`^${expected}$`));
    expect(t).not.toHaveTextContent("shadow");
  });

  it("the mock sources use the backend's keys", () => {
    for (const k of ["paper_outcomes", "readiness", "forward_tests", "rule_studies", "promotions", "lab"]) {
      expect(MOCK_EXPERIMENTS.sources[k]).toBeDefined();
    }
    expect(MOCK_EXPERIMENTS.sources.lab_ledger).toBeUndefined();
    expect(MOCK_EXPERIMENTS.sources["rows:shadow_arm"]?.ok).toBe(false);
  });
});

describe("Experiments: new strategies, families, groups and ledgers appear without a code change", () => {
  it("shows every family the API names, including Other strategies, in the API's order", async () => {
    stubApi();
    renderScreen();
    const other = await screen.findByTestId("family-other");
    expect(within(other).getByText("Other strategies")).toBeInTheDocument();
    expect(within(other).getByTestId("row-hedge/spy_put")).toBeInTheDocument();
    // A planned module sleeve and a planned rule arm, before their first fill: listed, with 0 closed.
    expect(screen.getByTestId("row-module/new_signal")).toBeInTheDocument();
    expect(screen.getByTestId("row-rulearm/s3_entry_rules/F")).toBeInTheDocument();
    const order = Array.from(document.querySelectorAll("tbody[data-testid^='family-']")).map((el) =>
      el.getAttribute("data-testid")
    );
    expect(order.indexOf("family-other")).toBe(order.length - 1);
  });

  it("an unknown family and an unknown ledger still render: own group, own filter chip", async () => {
    const snapshot: ExperimentsSnapshot = {
      ...MOCK_EXPERIMENTS,
      families: [...(MOCK_EXPERIMENTS.families ?? []), { id: "brand_new", label: "Brand-new family", short: "new" }],
      ledgers: { ...MOCK_EXPERIMENTS.ledgers, sandbox: { available: true, reason: null } },
      rows: [
        ...MOCK_EXPERIMENTS.rows,
        { ...MOCK_EXPERIMENTS.rows[1], sleeve_id: "bn/one", family: "brand_new", group: "bn", ledger: "sandbox" },
        // A family the API did not even name: shown under its id, never dropped.
        { ...MOCK_EXPERIMENTS.rows[1], sleeve_id: "zz/two", family: "unnamed_family", group: "zz", ledger: "main" },
      ],
    };
    stubApi(snapshot);
    renderScreen();
    const bn = await screen.findByTestId("family-brand_new");
    expect(within(bn).getByText("Brand-new family")).toBeInTheDocument();
    expect(within(screen.getByTestId("family-unnamed_family")).getByText("unnamed_family")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("ledger-filter-sandbox"));
    await waitFor(() => expect(screen.queryByTestId("row-main_pipeline")).toBeNull());
    expect(screen.getByTestId("row-bn/one")).toBeInTheDocument();
  });

  it("splits a family into its groups when it has more than one (each lab group, each study)", async () => {
    stubApi();
    renderScreen();
    const lab = await screen.findByTestId("family-lab");
    expect(within(lab).getByTestId("group-lab-l1_momentum")).toBeInTheDocument();
    expect(within(lab).getByTestId("group-lab-l5_short_term_reversal")).toBeInTheDocument();
    // A family with one group gets no sub-header.
    expect(within(screen.getByTestId("family-main_pipeline")).queryByTestId(/^group-/)).toBeNull();
  });

  it("falls back to the built-in family order when an older backend sends no families", async () => {
    const { families: _omit, ...rest } = MOCK_EXPERIMENTS;
    void _omit;
    stubApi(rest as ExperimentsSnapshot);
    renderScreen();
    expect(await screen.findByTestId("family-main_pipeline")).toBeInTheDocument();
    expect(within(screen.getByTestId("family-other")).getByText("Other strategies")).toBeInTheDocument();
  });
});

describe("Experiments: lab arms from the lab registry", () => {
  it("lists registered lab arms before they trade, with their study doc, control and operator-OK status", async () => {
    stubApi();
    renderScreen();
    const lab = await screen.findByTestId("family-lab");
    expect(within(lab).getByTestId("group-lab-l4_etf_trend")).toBeInTheDocument();
    expect(within(lab).getByTestId("group-lab-control")).toBeInTheDocument();
    expect(within(lab).getByTestId("row-lab/l4_etf_trend/trend")).toHaveTextContent("▲Not started");
    fireEvent.click(screen.getByTestId("open-lab/l1_momentum/managed"));
    const doc = await screen.findByTestId("sleeve-study-doc");
    expect(doc).toHaveTextContent("docs/experiments/l1_momentum.md");
    expect(screen.queryByTestId("sleeve-rule-tests-link")).toBeNull();
  });
});

describe("Experiments: testing health strip", () => {
  it("renders the full strip under the guide and above the view toggle, in both views", async () => {
    stubApi();
    renderScreen();
    const strip = await screen.findByTestId("testing-health-strip");
    expect(strip).toHaveAttribute("data-variant", "full");
    for (const id of ["th-tile-nightly", "th-tile-track", "th-tile-lab", "th-tile-batch"]) {
      expect(within(strip).getByTestId(id)).toBeInTheDocument();
    }
    const toggle = screen.getByTestId("experiments-view-leaderboard");
    expect(strip.compareDocumentPosition(toggle) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(api.getTestingHealth).toHaveBeenCalledTimes(1);
  });
});

describe("M1 block and the module-sleeve blinding", () => {
  it("before the freeze: progress counts only, no difference or p, and a blinding notice", async () => {
    stubApi();
    renderScreen();
    const panel = await screen.findByTestId("m1-panel");
    expect(within(panel).getByTestId("m1-state")).toHaveTextContent("Collecting");
    expect(within(panel).getByTestId("m1-blinding-notice")).toHaveTextContent("trips entered on or before 2026-11-27");
    expect(within(panel).getByTestId("m1-sleeve-module/control_random")).toHaveTextContent("14 / 120");
    expect(within(panel).getAllByTestId(/^m1-sleeve-/)).toHaveLength(19);
    expect(within(panel).getByTestId("m1-progress")).toHaveTextContent("Control: 14 of 120 trips");
    expect(within(panel).queryByTestId("m1-verdict-table")).not.toBeInTheDocument();
    expect(panel).not.toHaveTextContent(/Holm p|D \(pts\)|Beats the control/);
  });

  it("marks the module rows whose figures are already-seen data", async () => {
    stubApi();
    renderScreen();
    const chip = await screen.findByTestId("seen-data-module/momentum");
    expect(chip).toHaveTextContent("seen data ≤ 2026-11-27");
    expect(chip.getAttribute("title")).toMatch(/4 later trip\(s\)/);
    expect(screen.queryByTestId("seen-data-main_pipeline")).not.toBeInTheDocument();
    expect(screen.getByTestId("tile-beating")).toHaveTextContent("on or before 2026-11-27 only");
  });

  it("once frozen: the verdicts from the read file, and no seen-data marks", async () => {
    stubApi(MOCK_EXPERIMENTS_M1_FROZEN);
    renderScreen();
    const panel = await screen.findByTestId("m1-panel");
    expect(within(panel).getByTestId("m1-state")).toHaveTextContent("Read frozen");
    expect(within(panel).queryByTestId("m1-blinding-notice")).not.toBeInTheDocument();
    expect(within(panel).getByTestId("m1-verdict-cross_sectional_momentum")).toHaveTextContent("Beats the control");
    expect(within(panel).getByTestId("m1-verdict-forecast_alignment")).toHaveTextContent("Underpowered");
    expect(within(panel).getByTestId("m1-verdicts")).toHaveTextContent("1 of 18 modules beat the control");
    expect(screen.queryByTestId("seen-data-module/momentum")).not.toBeInTheDocument();
  });

  it("an unreadable read file keeps the blinding and says why", async () => {
    stubApi({ ...MOCK_EXPERIMENTS, m1: MOCK_M1_FROZEN_UNREADABLE });
    renderScreen();
    const panel = await screen.findByTestId("m1-panel");
    expect(within(panel).getByTestId("m1-frozen-unreadable")).toHaveTextContent("registered module list differs");
    expect(within(panel).getByTestId("m1-blinding-notice")).toBeInTheDocument();
    expect(within(panel).getByTestId("m1-progress")).toBeInTheDocument();
  });

  it("unreadable trades: an honest unavailable, never zero counts", async () => {
    stubApi({ ...MOCK_EXPERIMENTS, m1: MOCK_M1_UNAVAILABLE });
    renderScreen();
    const panel = await screen.findByTestId("m1-panel");
    expect(within(panel).getByTestId("m1-unavailable")).toHaveTextContent("database is locked");
    expect(within(panel).queryByTestId("m1-progress")).not.toBeInTheDocument();
  });

  it("an older backend with no m1 block shows no M1 panel", async () => {
    const { m1: _m1, ...old } = MOCK_EXPERIMENTS;
    stubApi(old);
    renderScreen();
    await screen.findByTestId("experiments-table");
    expect(screen.queryByTestId("m1-panel")).not.toBeInTheDocument();
  });

  it("the module drawer says its trades and curves are already-seen data only", async () => {
    stubApi();
    renderScreen();
    fireEvent.click(await screen.findByTestId("open-module/momentum"));
    expect(await screen.findByTestId("sleeve-m1-blinding-notice")).toHaveTextContent("4 later close(s)");
  });

  it("the edge check says why the sleeve-vs-IC card is withheld while M1 collects", () => {
    const checks = buildEdgeChecks(MOCK_EXPERIMENTS.rows.find((r) => r.sleeve_id === "module/momentum")!,
      MOCK_EXPERIMENT_DETAILS["module/momentum"], { card: MOCK_DIAGNOSTIC_SLEEVE_IC_WITHHELD, error: null, loading: false });
    const ic = checks.find((c) => c.key === "ic")!;
    expect(ic.glyph).toBe("—");
    expect(ic.text).toMatch(/^Withheld until M1's read is frozen/);
  });
});

// batch review 15 br015: paper sleeves after the paper-sleeves switch are on "sleeves" or "main+sleeves".
describe("Experiments: the paper-sleeves ledger", () => {
  it("a '+'-joined ledger belongs to each ledger it names", () => {
    expect(experimentRowOnLedger({ ledger: "main+sleeves" }, "main")).toBe(true);
    expect(experimentRowOnLedger({ ledger: "main+sleeves" }, "sleeves")).toBe(true);
    expect(experimentRowOnLedger({ ledger: "main+sleeves" }, "lab")).toBe(false);
    expect(experimentRowOnLedger({ ledger: "sleeves" }, "main")).toBe(false);
    expect(experimentRowOnLedger({ ledger: "lab" }, "all")).toBe(true);
    expect(ledgerLabel("main+sleeves")).toBe("Main + Sleeves");
    expect(ledgerLabel("sandbox")).toBe("sandbox");
  });

  it("gets a 'Sleeves' chip right after Main", () => {
    expect(ledgerFilters(MOCK_EXPERIMENTS.ledgers).map((f) => f.label)).toEqual(["All", "Main", "Sleeves", "Lab", "Shadow"]);
  });

  it("the Sleeves chip lists sleeves and main+sleeves rows; Main keeps the main+sleeves row too", async () => {
    stubApi();
    renderScreen();
    await screen.findByTestId("row-main_pipeline");
    expect(screen.getByTestId("ledger-module/momentum")).toHaveTextContent("Main + Sleeves");
    expect(screen.getByTestId("ledger-module/momentum")).toHaveTextContent("1 legacy open on main");
    // legacy_open_on_main 0: nothing to say.
    expect(screen.getByTestId("ledger-forward_test/spy_timing/trend_filter")).not.toHaveTextContent("legacy");

    fireEvent.click(screen.getByTestId("ledger-filter-sleeves"));
    await waitFor(() => expect(screen.queryByTestId("row-main_pipeline")).toBeNull());
    expect(screen.getByTestId("row-module/momentum")).toBeInTheDocument();
    expect(screen.getByTestId("row-forward_test/spy_timing/trend_filter")).toBeInTheDocument();
    expect(screen.queryByTestId("row-lab/l1_momentum/managed")).toBeNull();

    fireEvent.click(screen.getByTestId("ledger-filter-main"));
    await waitFor(() => expect(screen.getByTestId("row-main_pipeline")).toBeInTheDocument());
    expect(screen.getByTestId("row-module/momentum")).toBeInTheDocument();
    expect(screen.queryByTestId("row-forward_test/spy_timing/trend_filter")).toBeNull();
  });

  it("states the recorded switch instant", async () => {
    stubApi();
    renderScreen();
    expect(await screen.findByTestId("sleeves-ledger-note")).toHaveTextContent(/separate paper-sleeves ledger since/);
  });

  it("an unavailable sleeves ledger is a warning with its reason, never a quiet empty chip", async () => {
    stubApi(MOCK_EXPERIMENTS_LEDGER_STATES);
    renderScreen();
    expect(await screen.findByTestId("ledger-unavailable-sleeves")).toHaveTextContent("PAPER_SLEEVES_LEDGER_ENABLED=false");
    expect(screen.queryByTestId("sleeves-ledger-note")).toBeNull();
  });
});
