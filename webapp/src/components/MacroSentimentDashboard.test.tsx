/**
 * MacroSentimentDashboard.test.tsx — honesty branches for the macro health
 * rows. A snapshot value that is missing/fallback arrives as `value: null`
 * (api/data_api.py::get_macro_sentiment); it must render "—", never a bar
 * (the old backend coerced it to 0.0, which scored as maximum calm).
 */
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import MacroSentimentDashboard from "./MacroSentimentDashboard";
import { api } from "../api/client";
import type { MacroSentimentResponse } from "../api/types";

const fixture: MacroSentimentResponse = {
  macro_data: [
    { subject: "VIX (Volatility)", value: 78, trend: "up", reason: null },
    {
      subject: "High-Yield OAS (Credit Stress)",
      value: null,
      trend: "flat",
      reason: "Unavailable in the latest snapshot (missing or fallback data).",
    },
  ],
  is_synthetic: false,
  reason: null,
};

describe("MacroSentimentDashboard", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders '—' for a null-valued row and a bar for a measured one", async () => {
    vi.spyOn(api, "getMacroSentiment").mockResolvedValue(fixture);
    render(<MacroSentimentDashboard />);
    await screen.findByText("High-Yield OAS (Credit Stress)");

    const nullValue = screen.getByTestId("macro-driver-value-1");
    expect(nullValue).toHaveTextContent("—");
    expect(nullValue).toHaveAttribute("title", expect.stringContaining("Unavailable"));
    expect(screen.getByTestId("macro-driver-1").querySelector(".macro-driver-fill")).toBeNull();

    const measured = screen.getByTestId("macro-driver-0").querySelector(".macro-driver-fill") as HTMLElement;
    expect(measured).not.toBeNull();
    expect(measured.style.width).toBe("78%");
    expect(screen.queryByTestId("macro-driver-value-0")).not.toBeInTheDocument();
  });

  it("renders the empty-state reason when there is no snapshot", async () => {
    vi.spyOn(api, "getMacroSentiment").mockResolvedValue({
      macro_data: [],
      is_synthetic: false,
      reason: "No state snapshot yet — run the pipeline first.",
    });
    render(<MacroSentimentDashboard />);
    expect(await screen.findByText(/No state snapshot yet/)).toBeInTheDocument();
  });
});
