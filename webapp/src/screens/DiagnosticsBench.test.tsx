/**
 * DiagnosticsBench.test.tsx — group layout from the index, independent per-card loading and
 * failure, and the honesty branches: unavailable with a copyable how_to_produce, a readiness
 * {error}, null headline values as dashes, details as a readable key/value list.
 */
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DiagnosticsBench, fmtValue } from "./DiagnosticsBench";
import { api } from "../api/client";
import { MOCK_DIAGNOSTICS, MOCK_DIAGNOSTICS_INDEX, MOCK_DIAGNOSTICS_INDEX_FAILED } from "../api/mock";
import { ApiError } from "../api/types";

function renderScreen() {
  return render(
    <MemoryRouter>
      <DiagnosticsBench />
    </MemoryRouter>
  );
}

beforeEach(() => {
  vi.spyOn(api, "getDiagnosticsIndex").mockResolvedValue(MOCK_DIAGNOSTICS_INDEX);
  vi.spyOn(api, "getDiagnostic").mockImplementation(async (id: string) => MOCK_DIAGNOSTICS[id]);
});
afterEach(() => vi.restoreAllMocks());

describe("Diagnostics bench", () => {
  it("lays cards out in the three groups the index names", async () => {
    renderScreen();
    for (const g of ["track_record", "signals", "costs"]) {
      expect(await screen.findByTestId(`diag-group-${g}`)).toBeInTheDocument();
    }
    expect(within(screen.getByTestId("diag-group-signals")).getByTestId("diag-card-sleeve_ic")).toBeInTheDocument();
    expect(within(screen.getByTestId("diag-group-costs")).getByTestId("diag-card-fill_realism")).toBeInTheDocument();
    expect(within(screen.getByTestId("diag-group-track_record")).getByTestId("diag-card-record_integrity")).toBeInTheDocument();
  });

  it("shows a computed card: question, headline, sample n and effective n, computed time and cached flag", async () => {
    renderScreen();
    const card = await screen.findByTestId("diag-card-sleeve_ic");
    expect(await within(card).findByTestId("diag-headline-sleeve_ic")).toHaveTextContent("Comparable modules");
    expect(card).toHaveTextContent("Does each module's paper sleeve agree with its cross-sectional IC?");
    expect(within(card).getByTestId("diag-sample-sleeve_ic")).toHaveTextContent("Sample n 11 · effective n 4.2");
    expect(within(card).getByTestId("diag-meta-sleeve_ic")).toHaveTextContent("Computed");
    expect(within(card).getByTestId("diag-meta-sleeve_ic")).not.toHaveTextContent("cached");
    const influence = await screen.findByTestId("diag-meta-signal_influence");
    expect(influence).toHaveTextContent("cached");
  });

  it("marks a tone with a glyph and word only where the backend set it", async () => {
    renderScreen();
    const card = await screen.findByTestId("diag-card-sleeve_ic");
    const items = await within(card).findAllByTestId("diag-headline-item-sleeve_ic");
    expect(items[2]).toHaveTextContent("▲");
    expect(items[2]).toHaveTextContent("warning");
    expect(items[0]).not.toHaveTextContent("▲");
    expect(items[0]).not.toHaveTextContent("●");
  });

  it("an artifact that is missing shows its reason and a copyable command", async () => {
    renderScreen();
    const un = await screen.findByTestId("diag-unavailable-record_integrity");
    expect(un).toHaveTextContent("Unavailable: Not produced yet.");
    expect(within(un).getByTestId("diag-record_integrity-composed")).toHaveTextContent(
      "scripts/audit_synthetic_data_leftovers.py"
    );
    expect(within(un).getByTestId("diag-record_integrity-copy")).toBeInTheDocument();
    const un2 = await screen.findByTestId("diag-unavailable-v3x_tail_attribution");
    expect(within(un2).getByTestId("diag-v3x_tail_attribution-composed")).toHaveTextContent("paper_rules_tail_attribution");
  });

  it("a readiness diagnostic that returned {error} is unavailable with that error, no numbers", async () => {
    renderScreen();
    const un = await screen.findByTestId("diag-unavailable-independent_bets");
    expect(un).toHaveTextContent("ValueError: clustering needs at least 2 trades");
    expect(screen.queryByTestId("diag-headline-independent_bets")).toBeNull();
    expect(screen.queryByTestId("diag-sample-independent_bets")).toBeNull();
  });

  it("renders null headline values as a dash, never zero", async () => {
    renderScreen();
    const head = await screen.findByTestId("diag-headline-ic_coverage");
    const items = within(head).getAllByTestId("diag-headline-item-ic_coverage");
    expect(items).toHaveLength(3);
    for (const it of items) {
      expect(it).toHaveTextContent("—");
      expect(it).not.toHaveTextContent(/\b0\b/);
    }
  });

  it("shows an artifact's age reason while still serving its numbers", async () => {
    renderScreen();
    expect(await screen.findByTestId("diag-reason-paper_cost_calibration")).toHaveTextContent("Artifact is 9 days old.");
    expect(screen.getByTestId("diag-headline-paper_cost_calibration")).toHaveTextContent("4.50 bps");
    expect(screen.getByTestId("diag-headline-paper_cost_calibration")).toHaveTextContent("within noise");
  });

  it("formats shares as percentages, counts plain and text values as text", async () => {
    renderScreen();
    const inf = await screen.findByTestId("diag-headline-signal_influence");
    expect(inf).toHaveTextContent("Largest variance share23.0%");
    expect(inf).toHaveTextContent("Largest variance modulewide");
    expect(inf).toHaveTextContent("Sessions38");
    const fill = await screen.findByTestId("diag-headline-fill_realism");
    expect(fill).toHaveTextContent("Partial-fill share1.4%");
    // Impact from the stored per-order fill contexts: bps, and ADV participation as a fraction.
    expect(fill).toHaveTextContent("Impact (notional-weighted)2.90 bps");
    expect(fill).toHaveTextContent("ADV participation (median)0.4%");
  });

  it("an available artifact keeps its refresh command collapsed under a disclosure; a missing one shows it open", async () => {
    renderScreen();
    const refresh = await screen.findByTestId("diag-refresh-paper_cost_calibration");
    expect(refresh.tagName).toBe("DETAILS");
    expect(refresh).not.toHaveAttribute("open");
    expect(within(refresh).getByTestId("diag-paper_cost_calibration-composed")).toHaveTextContent("--json-out");
    expect(screen.queryByTestId("diag-refresh-record_integrity")).toBeNull();
    expect(await screen.findByTestId("diag-record_integrity-composed")).toBeInTheDocument();
  });

  it("falls back to the index entry when the envelope's title, group and source are null", async () => {
    vi.spyOn(api, "getDiagnostic").mockImplementation(async (id: string) =>
      id === "sleeve_ic"
        ? {
            ...MOCK_DIAGNOSTICS.sleeve_ic,
            group: null,
            title: null,
            question: null,
            source: null,
            available: false,
            reason: "ImportError: No module named 'shared.research_diagnostics'",
            headline: [],
            detail: null,
          }
        : MOCK_DIAGNOSTICS[id]
    );
    renderScreen();
    const card = await screen.findByTestId("diag-card-sleeve_ic");
    expect(card).toHaveTextContent("Sleeve vs panel IC");
    expect(await screen.findByTestId("diag-unavailable-sleeve_ic")).toHaveTextContent("ImportError");
    expect(screen.getByTestId("diag-meta-sleeve_ic")).toHaveTextContent("source: computed");
  });

  it("details are a readable key/value list behind a disclosure, not raw JSON", async () => {
    renderScreen();
    const details = await screen.findByTestId("diag-details-sleeve_ic");
    expect(details.tagName).toBe("DETAILS");
    expect(details).toHaveTextContent("rank correlation");
    expect(details).toHaveTextContent("ic positive sleeve losing".replace(/ /g, "_"));
    expect(details.textContent).not.toContain("{");
    expect(details.textContent).not.toContain('"module"');
    expect(within(details).getAllByText("—").length).toBeGreaterThan(0); // null reasons
  });

  it("one card failing to load never blanks the others", async () => {
    vi.spyOn(api, "getDiagnostic").mockImplementation(async (id: string) => {
      if (id === "sleeve_ic") throw new ApiError("kaboom", 500);
      return MOCK_DIAGNOSTICS[id];
    });
    renderScreen();
    const bad = await screen.findByTestId("diag-error-sleeve_ic");
    expect(bad).toHaveTextContent("kaboom");
    expect(await screen.findByTestId("diag-headline-signal_influence")).toBeInTheDocument();
    expect(screen.getByTestId("diag-card-record_integrity")).toBeInTheDocument();
  });

  it("an index failure shows an error state with retry", async () => {
    vi.spyOn(api, "getDiagnosticsIndex").mockRejectedValue(new ApiError("index down", 500));
    renderScreen();
    expect(await screen.findByText("index down")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("copy button writes the command to the clipboard", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    renderScreen();
    fireEvent.click(await screen.findByTestId("diag-record_integrity-copy"));
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("audit_synthetic_data_leftovers.py"));
  });
});

describe("Diagnostics bench: index failure", () => {
  it("shows the index's own reason instead of claiming nothing is registered", async () => {
    vi.spyOn(api, "getDiagnosticsIndex").mockResolvedValue(MOCK_DIAGNOSTICS_INDEX_FAILED);
    renderScreen();
    const empty = await screen.findByTestId("diagnostics-empty");
    expect(empty).toHaveTextContent("The diagnostics index could not be built");
    expect(empty).toHaveTextContent("shared.research_diagnostics");
    expect(empty).not.toHaveTextContent("No diagnostics are registered");
  });

  it("an empty index with no reason keeps the plain empty message", async () => {
    vi.spyOn(api, "getDiagnosticsIndex").mockResolvedValue({ items: [], reason: null });
    renderScreen();
    expect(await screen.findByTestId("diagnostics-empty")).toHaveTextContent("No diagnostics are registered.");
  });

  it("the mock index lists all nine backend ids, including forecast_honest_n", () => {
    expect(MOCK_DIAGNOSTICS_INDEX.items.map((i) => i.id).sort()).toEqual(
      [
        "fill_realism", "forecast_honest_n", "ic_coverage", "independent_bets", "paper_cost_calibration",
        "record_integrity", "signal_influence", "sleeve_ic", "v3x_tail_attribution",
      ]
    );
    for (const it of MOCK_DIAGNOSTICS_INDEX.items) expect(MOCK_DIAGNOSTICS[it.id]).toBeDefined();
  });
});


describe("fmtValue: a tiny fraction never reads as zero (batch review #8)", () => {
  it("prints <0.1% for a real but tiny share, and a real 0 as 0.0%", () => {
    const item = (value: number) => ({ key: "k", label: "ADV share", value, unit: "fraction" }) as never;
    expect(fmtValue(item(0.0000114))).toBe("<0.1%");
    expect(fmtValue(item(-0.0000114))).toBe(">-0.1%");
    expect(fmtValue(item(0))).toBe("0.0%");
    expect(fmtValue(item(0.05))).toBe("5.0%");
  });
});
