/**
 * LabScoreboard.test.tsx — the paper lab scoreboard: sections, per-row facts, the no-peek rules
 * (counts and status only for rule-study and lab rows, a verdict only from a frozen read) and every
 * degraded shape (a section whose source is down, unknown counts, the route's own fallback).
 *
 * The component fetches through `api.getLabScoreboard`, stubbed up front so the screen never races
 * the mock client's artificial delay.
 */
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { GAP_FLATTERED_WARNING, LabScoreboard, SURVIVORSHIP_WARNING, backtestSentence, summaryParts } from "./LabScoreboard";
import { Experiments } from "../screens/Experiments";
import { api } from "../api/client";
import {
  MOCK_EXPERIMENTS,
  MOCK_LAB_SCOREBOARD,
  MOCK_LAB_SCOREBOARD_DEGRADED,
  MOCK_LAB_SCOREBOARD_EMPTY,
  MOCK_LAB_SCOREBOARD_READS,
} from "../api/mock";
import type { LabPriceChecks, LabScoreboardSnapshot } from "../api/types";

function stub(snapshot: LabScoreboardSnapshot) {
  return vi.spyOn(api, "getLabScoreboard").mockResolvedValue(snapshot);
}

function renderBoard() {
  return render(
    <MemoryRouter>
      <LabScoreboard />
    </MemoryRouter>
  );
}

afterEach(() => vi.restoreAllMocks());

const NO_PEEK_KINDS = ["rule_study", "lab", "standalone_study"];
const row = (id: string) => screen.getByTestId(`sb-row-${id}`);

describe("healthy scoreboard", () => {
  it("renders the six sections in order with their rows", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-main_pipeline");
    const kinds = Array.from(document.querySelectorAll("[data-testid^='sb-section-']")).map((e) =>
      e.getAttribute("data-testid")
    );
    expect(kinds).toEqual([
      "sb-section-main_pipeline",
      "sb-section-forward_test",
      "sb-section-module_sleeve",
      "sb-section-rule_study",
      "sb-section-lab",
      "sb-section-standalone_study",
    ]);
    for (const s of MOCK_LAB_SCOREBOARD.sections) {
      for (const r of s.rows) expect(screen.getByTestId(`sb-row-${r.id}`)).toBeInTheDocument();
    }
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual(
      expect.arrayContaining([expect.stringContaining("Rule studies"), expect.stringContaining("Paper lab")])
    );
  });

  it("shows the track record tile and the no-peek note", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    const tile = await screen.findByTestId("sb-tile-track-record");
    expect(tile).toHaveTextContent("38 / 50");
    expect(screen.getByTestId("sb-no-peek-note")).toHaveTextContent(/counts and status only/i);
  });

  it("main pipeline: counts, sample against the target, P&L and the Kelly read date", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-row-main_pipeline");
    expect(screen.getByTestId("sb-counts-main_pipeline")).toHaveTextContent("38 closed · 2 open trades");
    expect(screen.getByTestId("sb-sample-main_pipeline")).toHaveTextContent("38 / 50");
    expect(screen.getByTestId("sb-pnl-main_pipeline")).toHaveTextContent("$212.40");
    expect(screen.getByTestId("sb-readable-main_pipeline")).toHaveTextContent(/2026-12-18/);
    expect(screen.getByTestId("sb-control-main_pipeline")).toHaveTextContent(/no control: it is the live strategy/);
  });

  it("forward tests are grouped by strategy and an unmeasured P&L is a dash with its reason", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-forward_test");
    expect(screen.getByTestId("sb-group-forward_test-macd_trend")).toBeInTheDocument();
    expect(screen.getByTestId("sb-group-forward_test-rsi2_mean_reversion")).toBeInTheDocument();
    const pnl = screen.getByTestId("sb-pnl-dip-buyer/RSI2_Gated");
    expect(pnl).toHaveTextContent("—");
    expect(pnl).toHaveTextContent("no closed trades yet");
    expect(pnl).not.toHaveTextContent("$0");
  });

  it("module sleeves: the control, the skip reason, M1's plan and the withheld P&L", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-module_sleeve");
    expect(screen.getByTestId("sb-m1-line")).toHaveTextContent(/120 trips per sleeve/);
    expect(screen.getByTestId("sb-control-module/momentum")).toHaveTextContent("module/control_random");
    expect(within(row("module/quality")).getByTestId("sb-status-skipped")).toBeInTheDocument();
    expect(screen.getByTestId("sb-skip-module/quality")).toHaveTextContent("no scored universe this cycle");
    for (const id of ["module/momentum", "module/value", "module/quality", "module/control_random"]) {
      const pnl = screen.getByTestId(`sb-pnl-${id}`);
      expect(pnl).toHaveTextContent("—");
      expect(pnl).toHaveTextContent(/withheld until M1's read is frozen/);
    }
    expect(within(row("module/control_random")).getByTestId("sb-status-control")).toBeInTheDocument();
  });

  it("rule studies: counts, control, read date and hard stop; the paused and queued states", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-rule_study");
    expect(screen.getByTestId("sb-slots")).toHaveTextContent("2 of 5");
    expect(screen.getByTestId("sb-counts-s3_entry_rules")).toHaveTextContent("6 closed · 3 open legs");
    expect(screen.getByTestId("sb-readable-s3_entry_rules")).toHaveTextContent(/too few sessions to project a date/);
    expect(screen.getByTestId("sb-readable-s3_entry_rules")).toHaveTextContent(/Latest: 2027-05-26/);
    expect(within(row("s3_entry_rules")).getByTestId("sb-status-paused")).toBeInTheDocument();
    expect(within(row("s4_extended_hours_entries")).getByTestId("sb-status-ready")).toBeInTheDocument();
    const queued = row("s6_sizing");
    expect(within(queued).getByTestId("sb-status-not_started")).toBeInTheDocument();
    expect(screen.getByTestId("sb-counts-s6_sizing")).toHaveTextContent("— closed · — open legs");
    expect(screen.getByTestId("sb-counts-s6_sizing")).toHaveTextContent(/has not started/);
    expect(screen.getByTestId("sb-control-s2_atr_stop")).toHaveTextContent(/arm A/);
  });

  it("no peeking: rule-study and lab rows never show a P&L, and a verdict appears only on the frozen study", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-lab");
    for (const sec of MOCK_LAB_SCOREBOARD.sections.filter((s) => NO_PEEK_KINDS.includes(s.kind))) {
      for (const r of sec.rows) {
        const pnl = screen.getByTestId(`sb-pnl-${r.id}`);
        expect(pnl).toHaveTextContent("—");
        expect(pnl).not.toHaveTextContent("$");
        expect(pnl.textContent).toMatch(/withheld|nothing is traded|no paper P&L/);
      }
    }
    // Only the decided (frozen) study shows verdicts; every other study's arms show none.
    expect(screen.getByTestId("sb-arm-verdict-s2_atr_stop-B")).toHaveTextContent("NO_EDGE");
    expect(document.querySelectorAll("[data-testid^='sb-arm-verdict-']")).toHaveLength(3);
    expect(screen.queryByTestId("sb-verdict-s3_entry_rules")).toBeNull();
  });

  it("labs: every study and shared control, its control, planned n and both read dates", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-lab");
    for (let i = 1; i <= 9; i++) expect(screen.getByTestId(`sb-row-L${i}`)).toBeInTheDocument();
    expect(screen.getByTestId("sb-row-lab/control/equal_weight")).toBeInTheDocument();
    expect(screen.getByTestId("sb-control-L5")).toHaveTextContent("lab/control/equal_weight");
    expect(screen.getByTestId("sb-readable-L1")).toHaveTextContent(/2027-02-26/);
    expect(screen.getByTestId("sb-readable-L1")).toHaveTextContent(/fidelity read/);
    expect(screen.getByTestId("sb-readable-L1")).toHaveTextContent(/Latest: 2027-11-30/);
    expect(screen.getByTestId("sb-sample-L1")).toHaveTextContent(/Planned: the full backtest/);
    expect(within(row("L9")).getByTestId("sb-status-backtest_only")).toBeInTheDocument();
    expect(screen.getByTestId("sb-counts-L9")).toHaveTextContent("— closed · — open");
    expect(screen.getByTestId("sb-lab-ledger")).toHaveTextContent(/not started, planned start 2026-12-01/);
  });

  it("links to the settings page only where that page edits the section's switches", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    for (const kind of ["lab", "standalone_study"]) {
      expect(within(await screen.findByTestId(`sb-switches-${kind}`)).getByRole("link")).toHaveAttribute("href", "/settings/paper-broker");
    }
    for (const kind of ["forward_test", "module_sleeve", "rule_study"]) {
      expect(within(screen.getByTestId(`sb-switches-${kind}`)).queryByRole("link")).not.toBeInTheDocument();
    }
  });

  it("options and agent studies: counts, missed days, read dates and no result", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-standalone_study");
    expect(within(row("O1")).getByTestId("sb-status-not_started")).toBeInTheDocument();
    expect(screen.getByTestId("sb-status-reason-O1")).toHaveTextContent("no trade opens before 2027-01-04");
    expect(screen.getByTestId("sb-fact-O1-days-recorded")).toHaveTextContent(/3.*2026-12-23 to 2026-12-28/);
    expect(screen.getByTestId("sb-fact-O1-days-missed")).toHaveTextContent("0");
    expect(screen.getByTestId("sb-readable-O1")).toHaveTextContent("Latest: 2029-01-31");
    expect(within(row("A1")).getByTestId("sb-status-collecting")).toBeInTheDocument();
    expect(screen.getByTestId("sb-counts-A1")).toHaveTextContent("5 closed · 13 open trades");
    expect(screen.getByTestId("sb-sample-A1")).toHaveTextContent("11 / 252 usable days");
    expect(screen.getByTestId("sb-readable-A1")).toHaveTextContent("health check 2027-04-08 · verdict 2028-01-06");
    expect(screen.getByTestId("sb-fact-A1-days-without-a-usable-value")).toHaveTextContent("2027-01-08, 2027-01-13");
    for (const id of ["O1", "A1"]) {
      expect(screen.getByTestId(`sb-pnl-${id}`)).toHaveTextContent(/^Realized P&L—withheld until/);
      expect(screen.queryByTestId(`sb-verdict-${id}`)).not.toBeInTheDocument();
    }
  });

  it("an unknown operating count is a dash with its reason, and a row without facts still renders", async () => {
    const snap: LabScoreboardSnapshot = structuredClone(MOCK_LAB_SCOREBOARD);
    const rows = snap.sections[5].rows;
    rows[0].facts = [{ label: "Days missed", value: null, reason: "the market calendar could not be read" }];
    delete (rows[1] as Partial<(typeof rows)[number]>).facts; // a response cached before the field existed
    stub(snap);
    renderBoard();
    const fact = await screen.findByTestId("sb-fact-O1-days-missed");
    expect(fact).toHaveTextContent("—the market calendar could not be read");
    expect(fact).not.toHaveTextContent("0");
    expect(row("A1")).toBeInTheDocument();
  });

  it("each section names the setting that switches it, unknown when unreadable", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-switches-lab");
    expect(screen.getByTestId("sb-switches-forward_test")).toHaveTextContent("Forward-test sleeves: on");
    expect(screen.getByTestId("sb-switches-lab")).toHaveTextContent("Lab sleeves: unknown");
    expect(screen.queryByTestId("sb-switches-main_pipeline")).toBeNull();
  });

  it("an arm list opens to per-arm counts and the paper sleeve of an entry-rule arm", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-row-s3_entry_rules");
    const arm = screen.getByTestId("sb-arm-s3_entry_rules-B");
    expect(arm).toHaveTextContent("5 closed · 2 open legs");
    expect(arm).toHaveTextContent("rulearm/s3_entry_rules/B");
  });
});

describe("finished backtests", () => {
  it("shows the outcome, the yearly gap in words and each check, with an unknown check never a yes or no", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    const l3 = await screen.findByTestId("sb-backtest-L3");
    expect(l3).toHaveTextContent("Passed");
    expect(l3).toHaveTextContent("+6.0% a year against multifactor: better");
    expect(l3).toHaveTextContent("Checks met: 5 of 5");
    // Outside the collapsed list: a pass is never shown without it.
    expect(within(l3).getByText(SURVIVORSHIP_WARNING).closest("details")).toBeNull();
    expect(within(screen.getByTestId("sb-backtest-L4")).getByText(GAP_FLATTERED_WARNING).closest("details")).toBeNull();
    const l1 = screen.getByTestId("sb-backtest-L1");
    expect(l1).toHaveTextContent("Not passed");
    expect(l1).toHaveTextContent("-4.0% a year against raw: worse");
    const l6 = screen.getByTestId("sb-backtest-L6");
    expect(l6).toHaveTextContent("Waiting on a check");
    expect(l6).toHaveTextContent("after adjusting for market risk");
    expect(screen.getByTestId("sb-check-L6-lottery")).toHaveTextContent(/^Not known yet/);
  });

  it("a study with no result says why and shows no badge or number", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    expect(await screen.findByTestId("sb-backtest-L7")).toHaveTextContent("Backtest resultthe backtest has not been read yet");
    expect(screen.getByTestId("sb-backtest-L10")).toHaveTextContent(/closed on 2026-12-02/);
    expect(screen.getByTestId("sb-backtest-L5")).toHaveTextContent(/unreadable/);
    expect(screen.getByTestId("sb-backtest-L9")).toHaveTextContent(/luck benchmark/);
    for (const id of ["L5", "L7", "L9", "L10"]) expect(screen.getByTestId(`sb-backtest-${id}`).querySelector(".badge")).toBeNull();
    expect(screen.queryByTestId("sb-backtest-lab/control/random")).toBeNull();
    expect(screen.queryByTestId("sb-backtest-main_pipeline")).toBeNull();
  });

  it("a finished read with no numbers says No answer and why, not that it is waiting", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    const l8 = await screen.findByTestId("sb-backtest-L8");
    expect(l8).toHaveTextContent("No answer");
    expect(l8).toHaveTextContent("an arm never held a name");
    expect(l8).not.toHaveTextContent("Waiting on a check");
  });

  it("judges L17 on its own stricter bar", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    const l17 = await screen.findByTestId("sb-backtest-L17");
    expect(l17).toHaveTextContent("Not passed");
    expect(l17).toHaveTextContent("too small to tell from chance");
  });

  it("an older cached payload (five sections, rows without the field) still renders", async () => {
    const old = JSON.parse(JSON.stringify(MOCK_LAB_SCOREBOARD)) as typeof MOCK_LAB_SCOREBOARD;
    old.sections = old.sections.slice(0, 5);
    for (const s of old.sections) for (const r of s.rows) delete (r as Partial<typeof r>).backtest;
    stub(old);
    renderBoard();
    expect(await screen.findByTestId("sb-row-L3")).toBeInTheDocument();
    expect(screen.queryByTestId("sb-backtest-L3")).toBeNull();
  });

  it("calls a gap too small to tell from chance when neither side is significant", () => {
    const b = MOCK_LAB_SCOREBOARD.sections.flatMap((s) => s.rows).find((r) => r.id === "L3")!.backtest!;
    expect(backtestSentence({ ...b, p_better: 0.4, p_worse: 0.6 })).toMatch(/too small to tell from chance/);
    expect(backtestSentence({ ...b, p_better: null, p_worse: null })).not.toMatch(/better|worse/);
    expect(backtestSentence({ ...b, diff_annualized: null, reason: "no days" })).toBe("no days");
  });

  it("forecast studies show a status and read date, never a result", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-section-standalone_study");
    expect(screen.getByTestId("sb-readable-F1")).toHaveTextContent("2027-01-15");
    expect(screen.getByTestId("sb-row-F2")).toHaveTextContent("its result is saved");
    for (const id of ["F1", "F2"]) expect(screen.getByTestId(`sb-pnl-${id}`)).toHaveTextContent(/nothing is traded/);
  });
});

describe("degraded scoreboard", () => {
  it("a section whose source is down says why and shows no rows; counts are dashes, never 0", async () => {
    stub(MOCK_LAB_SCOREBOARD_DEGRADED);
    renderBoard();
    await screen.findByTestId("sb-section-forward_test");
    expect(screen.getByTestId("sb-reason-forward_test")).toHaveTextContent(/Forward tests unavailable: .*database is locked/);
    expect(screen.getByTestId("sb-reason-module_sleeve")).toHaveTextContent(/unavailable/);
    expect(document.querySelectorAll("[data-testid^='sb-row-macd']")).toHaveLength(0);
    expect(screen.getByTestId("sb-counts-main_pipeline")).toHaveTextContent("— closed · — open");
    expect(screen.getByTestId("sb-counts-s2_atr_stop")).toHaveTextContent("— closed · — open legs");
    expect(screen.getByTestId("sb-counts-s2_atr_stop")).not.toHaveTextContent(/\b0 closed/);
    expect(screen.getByTestId("sb-counts-L1")).toHaveTextContent("— closed · — open trades");
    expect(within(row("L1")).getByTestId("sb-status-unavailable")).toBeInTheDocument();
    expect(within(row("L9")).getByTestId("sb-status-backtest_only")).toBeInTheDocument();
    expect(screen.getByTestId("sb-tile-track-record")).toHaveTextContent("—");
  });

  it("names every failed source", async () => {
    stub(MOCK_LAB_SCOREBOARD_DEGRADED);
    renderBoard();
    expect(await screen.findByTestId("sb-source-failed-experiments")).toHaveTextContent(/database is locked/);
    expect(screen.queryByTestId("sb-source-failed-rule_studies")).toBeNull();
  });

  it("the route's own fallback: a warn notice and every section unavailable", async () => {
    stub(MOCK_LAB_SCOREBOARD_EMPTY);
    renderBoard();
    expect(await screen.findByTestId("sb-error-notice")).toHaveTextContent(/lab scoreboard unavailable/);
    for (const s of MOCK_LAB_SCOREBOARD_EMPTY.sections) {
      expect(screen.getByTestId(`sb-reason-${s.kind}`)).toHaveTextContent(/unavailable/);
    }
    expect(screen.getByTestId("sb-tile-tests")).toHaveTextContent("0");
  });

  it("a failed request is the honest error state", async () => {
    vi.spyOn(api, "getLabScoreboard").mockRejectedValue(new Error("boom"));
    renderBoard();
    expect(await screen.findByText(/boom/)).toBeInTheDocument();
    expect(screen.queryByTestId("sb-section-lab")).toBeNull();
  });
});

describe("saved paper reads", () => {
  it("before any read is saved no row has a read block", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    await screen.findByTestId("sb-row-L1");
    expect(screen.queryByTestId(/^sb-reads-/)).toBeNull();
  });

  it("shows each saved read with its result, headline and details, and the row's new status and date", async () => {
    stub(MOCK_LAB_SCOREBOARD_READS);
    renderBoard();
    const l1 = await screen.findByTestId("sb-reads-L1");
    expect(l1).toHaveTextContent("3-month fidelity read");
    expect(l1).toHaveTextContent("Passed");
    expect(l1).toHaveTextContent(/matched their backtest replay/);
    expect(l1).toHaveTextContent("Details (2)");
    expect(screen.getByTestId("sb-readable-L1")).toHaveTextContent(/2027-11-30 \(edge read\)/);
    const l6 = screen.getByTestId("sb-reads-L6");
    expect(l6).toHaveTextContent("Drop");
    expect(l6).toHaveTextContent(/keep trading until you stop them/);
    expect(within(row("L6")).getByTestId("sb-status-decided")).toBeInTheDocument();
    expect(screen.getByTestId("sb-readable-L6")).toHaveTextContent(/every registered read is saved/);
    expect(screen.getByTestId("sb-reads-A1")).toHaveTextContent("Not shown to be picking");
    expect(screen.getByTestId("sb-reads-O1")).toHaveTextContent(/The study gives no verdict/);
  });

  it("a failed read has no next date, and an unreadable file is never shown as a result", async () => {
    stub(MOCK_LAB_SCOREBOARD_READS);
    renderBoard();
    expect(await screen.findByTestId("sb-reads-L5")).toHaveTextContent("Failed");
    expect(screen.getByTestId("sb-readable-L5")).toHaveTextContent("—");
    expect(screen.getByTestId("sb-readable-L5")).toHaveTextContent(/clock is restarted/);
    const l3 = screen.getByTestId("sb-reads-L3");
    expect(l3).toHaveTextContent("Unreadable");
    expect(l3).not.toHaveTextContent(/Passed|Failed|Details/);
  });

  it("a cached response from before the field existed still renders", async () => {
    const old = structuredClone(MOCK_LAB_SCOREBOARD);
    for (const s of old.sections) for (const r of s.rows) delete (r as { paper_reads?: unknown }).paper_reads;
    stub(old);
    renderBoard();
    expect(await screen.findByTestId("sb-row-L1")).toBeInTheDocument();
  });

  it("every saved read in the fixture sits on a lab, options or agent row", () => {
    const rows = MOCK_LAB_SCOREBOARD_READS.sections.flatMap((s) => s.rows).filter((r) => r.paper_reads.length > 0);
    expect(rows.map((r) => r.id).sort()).toEqual(["A1", "L1", "L3", "L5", "L6", "O1"]);
    for (const r of rows) expect(r.realized_pnl).toBeNull();
    const by = MOCK_LAB_SCOREBOARD_READS.summary.by_status;
    expect(Object.values(by).reduce((a, b) => a + (b ?? 0), 0)).toBe(MOCK_LAB_SCOREBOARD_READS.summary.tests);
  });
});

describe("fixtures", () => {
  it("the summary matches the rows (controls excluded)", () => {
    for (const snap of [MOCK_LAB_SCOREBOARD, MOCK_LAB_SCOREBOARD_DEGRADED]) {
      const rows = snap.sections.flatMap((s) => s.rows).filter((r) => !r.is_control);
      expect(snap.summary.tests).toBe(rows.length);
      expect(Object.values(snap.summary.by_status).reduce((a, b) => a + (b ?? 0), 0)).toBe(rows.length);
    }
  });

  it("no rule-study or lab fixture row carries a P&L or an unfrozen verdict", () => {
    for (const snap of [MOCK_LAB_SCOREBOARD, MOCK_LAB_SCOREBOARD_DEGRADED]) {
      for (const s of snap.sections.filter((x) => NO_PEEK_KINDS.includes(x.kind))) {
        for (const r of s.rows) {
          expect(r.realized_pnl).toBeNull();
          expect(r.realized_pnl_reason).toBeTruthy();
          if (r.status !== "decided" && r.status !== "adopted") {
            expect(r.arms.every((a) => a.verdict == null)).toBe(true);
          }
        }
      }
    }
  });

  it("the healthy fixture's track record matches the Experiments mock", () => {
    expect(MOCK_LAB_SCOREBOARD.track_record.closed).toBe(MOCK_EXPERIMENTS.track_record.closed);
    expect(MOCK_LAB_SCOREBOARD.track_record.target).toBe(MOCK_EXPERIMENTS.track_record.target);
  });
});

describe("Experiments view toggle", () => {
  const showModal = vi.fn();
  it("defaults to the leaderboard, switches to the scoreboard and back", async () => {
    HTMLDialogElement.prototype.showModal = showModal as unknown as HTMLDialogElement["showModal"];
    vi.spyOn(api, "getExperiments").mockResolvedValue(MOCK_EXPERIMENTS);
    const sb = stub(MOCK_LAB_SCOREBOARD);
    render(
      <MemoryRouter initialEntries={["/strategies/experiments"]}>
        <Experiments />
      </MemoryRouter>
    );
    expect(await screen.findByTestId("experiments-table")).toBeInTheDocument();
    expect(sb).not.toHaveBeenCalled(); // only the active view fetches
    fireEvent.click(screen.getByTestId("experiments-view-scoreboard"));
    expect(await screen.findByTestId("lab-scoreboard")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("sb-section-lab")).toBeInTheDocument());
    expect(screen.queryByTestId("experiments-table")).toBeNull();
    expect(screen.getByTestId("experiments-view-scoreboard")).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByTestId("experiments-view-leaderboard"));
    expect(await screen.findByTestId("experiments-table")).toBeInTheDocument();
  });

  it("opens on the scoreboard from ?view=scoreboard", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    render(
      <MemoryRouter initialEntries={["/strategies/experiments?view=scoreboard"]}>
        <Experiments />
      </MemoryRouter>
    );
    expect(await screen.findByTestId("sb-section-main_pipeline")).toBeInTheDocument();
  });
});

// Batch review 13 (br008): the summary's breakdown lists every status the backend counts, so it
// always sums to the tile's test count; an unknown future key is rendered, never dropped.
describe("summary breakdown covers every counted status", () => {
  it("lists adopted, rolled back and backtest-only rows and sums to the test count", async () => {
    const snap: LabScoreboardSnapshot = {
      ...MOCK_LAB_SCOREBOARD,
      summary: {
        tests: 7,
        by_status: { collecting: 2, adopted: 1, rolled_back: 1, backtest_only: 1, unavailable: 1, not_started: 1 },
      },
    };
    stub(snap);
    renderBoard();
    const tile = await screen.findByTestId("sb-tile-tests");
    expect(tile).toHaveTextContent("1 adopted");
    expect(tile).toHaveTextContent("1 rolled back");
    expect(tile).toHaveTextContent("1 backtest only");
    const breakdown = tile.lastElementChild?.textContent ?? "";
    const sum = breakdown.split(" · ").map((part) => parseInt(part, 10));
    expect(sum.reduce((a, b) => a + b, 0)).toBe(7);
  });

  it("renders a status key it does not know rather than dropping it", () => {
    expect(summaryParts({ collecting: 1, brand_new_state: 2 })).toEqual(["1 collecting", "2 brand new state"]);
  });
});

describe("price checks", () => {
  const withChecks = (p: Partial<LabPriceChecks>): LabScoreboardSnapshot => ({
    ...MOCK_LAB_SCOREBOARD,
    sections: MOCK_LAB_SCOREBOARD.sections.map((s) => (s.kind === "lab" ? { ...s, price_checks: { ...s.price_checks!, ...p } } : s)),
  });

  it("gives the full count, how many stocks were checked, and the days behind it", async () => {
    stub(MOCK_LAB_SCOREBOARD);
    renderBoard();
    const box = await screen.findByTestId("sb-price-checks");
    expect(box).toHaveTextContent("12 days where a heavily traded stock's adjusted and real prices disagree, 1,843 stocks checked so far, 27 waiting; 1 more on stocks whose trading volume could not be judged.");
    expect(box).toHaveTextContent("MOCKB on 2024-04-02: adjusted +11.8%, real -0.4%");
    expect(box).toHaveTextContent("and 10 more.");
  });

  it("never reads an unchecked or unreadable store as clean", async () => {
    stub(withChecks({ open: 0, checked: 0, pending: 0, cases: [] }));
    const { unmount } = renderBoard();
    expect(await screen.findByTestId("sb-price-checks")).toHaveTextContent("Price checks: no stock has been checked yet.");
    unmount();
    stub(withChecks({ open: null, checked: null, pending: null, cases: [], reason: "database is locked" }));
    renderBoard();
    expect(await screen.findByTestId("sb-price-checks")).toHaveTextContent("unavailable (database is locked)");
  });
});
