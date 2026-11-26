import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CorporateActionsPanel, asUtcIso } from "./CorporateActionsPanel";
import { api } from "../api/client";
import {
  MOCK_CORPORATE_ACTIONS,
  MOCK_CORPORATE_ACTIONS_EMPTY,
  MOCK_CORPORATE_ACTIONS_MISSING_TABLE,
} from "../api/mock";
import type { CorporateActionsResponse } from "../api/types";

function renderPanel(r: CorporateActionsResponse) {
  vi.spyOn(api, "getCorporateActions").mockResolvedValue(r);
  return render(<CorporateActionsPanel />);
}

describe("CorporateActionsPanel", () => {
  afterEach(() => vi.restoreAllMocks());

  it("real tables with captions and column/row header scopes; attention table comes first", async () => {
    renderPanel(MOCK_CORPORATE_ACTIONS);
    const panel = await screen.findByTestId("ca-panel");
    const tables = within(panel).getAllByRole("table");
    expect(tables).toHaveLength(2);
    expect(tables[0]).toHaveAttribute("data-testid", "ca-attention");
    expect(within(tables[0]).getByText(/Needs review/).tagName).toBe("CAPTION");
    expect(within(tables[1]).getByText("Recorded corporate actions").tagName).toBe("CAPTION");
    for (const th of within(tables[1]).getAllByRole("columnheader")) expect(th).toHaveAttribute("scope", "col");
    expect(within(tables[0]).getByText("XYZ")).toHaveAttribute("scope", "row");
    expect(tables[0]).toHaveTextContent("split_type_blank");
  });

  it("an action's effects are hidden until expanded; a skipped effect shows its reason", async () => {
    renderPanel(MOCK_CORPORATE_ACTIONS);
    await screen.findByTestId("ca-panel");
    const key = "NVDA-2026-11-12-split";
    expect(screen.queryByTestId(`ca-effects-${key}`)).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId(`ca-toggle-${key}`));
    const effects = screen.getByTestId(`ca-effects-${key}`);
    expect(effects).toHaveTextContent("main_pipeline: applied");
    expect(effects).toHaveTextContent("skipped (position closed before ex-date)");
    expect(effects).toHaveTextContent("qty 3 → 6");
  });

  it("null fields render '—', never 0 or Invalid Date", async () => {
    renderPanel(MOCK_CORPORATE_ACTIONS);
    const row = await screen.findByTestId("ca-row-MSFT-2026-11-19-dividend");
    expect(row).toHaveTextContent("dividend —/share");
    expect(row).not.toHaveTextContent("Invalid");
    // (the "Effects (0)" button is a real count of recorded effects; every data cell is "—")
    const cells = within(row).getAllByRole("cell").slice(0, -1);
    for (const c of cells.slice(2)) expect(c.textContent).not.toMatch(/\b0\b/);
    expect(within(row).getAllByText("—").length).toBeGreaterThanOrEqual(3);
  });

  it("a naive applied_at is read as UTC, an aware one is left alone", () => {
    expect(asUtcIso("2026-11-10T15:00:00")).toBe("2026-11-10T15:00:00Z");
    expect(asUtcIso("2026-11-10 15:00:00")).toBe("2026-11-10T15:00:00Z");
    expect(asUtcIso("2026-11-10T15:00:00+00:00")).toBe("2026-11-10T15:00:00+00:00");
    expect(asUtcIso("2026-11-10T15:00:00Z")).toBe("2026-11-10T15:00:00Z");
  });

  it("missing table is 'unavailable' with the reason (not an empty table)", async () => {
    renderPanel(MOCK_CORPORATE_ACTIONS_MISSING_TABLE);
    expect(await screen.findByTestId("ca-unavailable")).toHaveTextContent("No corporate actions recorded yet (table not created).");
    expect(screen.queryByTestId("ca-actions")).not.toBeInTheDocument();
  });

  it("existing empty table renders empty tables with honest rows", async () => {
    renderPanel(MOCK_CORPORATE_ACTIONS_EMPTY);
    expect(await screen.findByTestId("ca-actions-empty")).toHaveTextContent("the table exists and is empty");
    expect(screen.getByTestId("ca-attention-empty")).toHaveTextContent("Nothing is waiting on you.");
    expect(screen.queryByTestId("ca-unavailable")).not.toBeInTheDocument();
  });

  it("a failed read is an error state", async () => {
    vi.spyOn(api, "getCorporateActions").mockRejectedValue(new Error("HTTP 500"));
    render(<CorporateActionsPanel />);
    expect(await screen.findByText(/HTTP 500/)).toBeInTheDocument();
    expect(screen.queryByTestId("ca-panel")).not.toBeInTheDocument();
  });
});

describe("CorporateActionsPanel: needs-review caption and detail_json shape", () => {
  afterEach(() => vi.restoreAllMocks());

  it("calls the list 'Needs review' (it includes applied rows flagged for review) and keeps status + reason columns", async () => {
    renderPanel(MOCK_CORPORATE_ACTIONS);
    const table = await screen.findByTestId("ca-attention");
    expect(within(table).getByText(/Needs review/)).toHaveTextContent("applied ones flagged for review");
    expect(within(table).getByText(/Needs review/).textContent).not.toMatch(/Needs attention/);
    const heads = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(heads).toContain("Status");
    expect(heads).toContain("Reason");
  });

  it("an action whose detail_json is a string (or an object) renders", async () => {
    if (!MOCK_CORPORATE_ACTIONS.available) throw new Error("fixture must be available");
    const base = MOCK_CORPORATE_ACTIONS.actions[0];
    renderPanel({
      ...MOCK_CORPORATE_ACTIONS,
      actions: [
        { ...base, symbol: "STR", detail_json: '{"raw": "string-encoded"}' },
        { ...base, symbol: "OBJ", detail_json: { note: "object" } },
      ],
    });
    expect(await screen.findByTestId(`ca-row-STR-${base.ex_date}-${base.action_type}`)).toBeInTheDocument();
    expect(screen.getByTestId(`ca-row-OBJ-${base.ex_date}-${base.action_type}`)).toBeInTheDocument();
  });
});
