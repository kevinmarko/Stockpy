/**
 * SignalDriverWeights.test.tsx — smoke tests for the universe-wide signal
 * driver-weight bar chart.
 *
 * `<ResponsiveContainer>` has zero layout in jsdom, so the actual Recharts
 * SVG bars never mount here (a well-known Recharts + jsdom limitation --
 * see ValidationTrend.test.tsx for this codebase's established precedent of
 * asserting on the chart section's `data-testid` wrapper instead). Likewise
 * Recharts only ever mounts a `<Tooltip>`'s content on a real mouse hover,
 * which jsdom's zero-layout container never produces -- so the tooltip is
 * exercised directly via the exported `SignalDriverTooltip` component
 * (hoisted to module scope specifically for this reason) rather than by
 * simulating a chart hover.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import SignalDriverWeights, { SignalDriverTooltip, type SHAPFeature } from "./SignalDriverWeights";

describe("SignalDriverWeights", () => {
  it("renders the chart section for a fixed data prop, bypassing the live fetch", () => {
    const data: SHAPFeature[] = [
      { name: "timeseries_momentum", value: 5.2 },
      { name: "multifactor", value: 3.1 },
    ];
    render(<SignalDriverWeights data={data} />);
    expect(screen.getByTestId("signal-driver-weights-chart")).toBeInTheDocument();
    expect(screen.getByText("Signal Driver Weights")).toBeInTheDocument();
  });

  it("renders the honest empty state for an empty data array, never crashing", () => {
    render(<SignalDriverWeights data={[]} />);
    expect(screen.getByTestId("signal-driver-weights-chart")).toBeInTheDocument();
    expect(
      screen.getByText("No tracked symbols yet — run the pipeline, then reload.")
    ).toBeInTheDocument();
  });

  it("tooltip shows the value in score points, never x100 as a percent", () => {
    // mean_abs_contribution is |score| x weight (weights ~10-45 points), so
    // 36 points used to render as "3600.0%".
    const point: SHAPFeature = { name: "macro_regime", value: 36 };
    render(<SignalDriverTooltip active payload={[{ payload: point }]} />);
    expect(screen.getByText("macro_regime")).toBeInTheDocument();
    expect(screen.getByText(/Mean \|Contribution\|: 36\.00 points/)).toBeInTheDocument();
    expect(screen.queryByText(/3600/)).not.toBeInTheDocument();
    expect(screen.queryByText(/%/)).not.toBeInTheDocument();
  });

  it("tooltip never shows a normalized share or config weight the live endpoint does not send", () => {
    const point: SHAPFeature = { name: "macd_momentum", value: 2.0 };
    render(<SignalDriverTooltip active payload={[{ payload: point }]} />);
    expect(screen.getByText(/2\.00 points/)).toBeInTheDocument();
    expect(screen.queryByText(/Normalized Contribution/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Absolute Config Weight/)).not.toBeInTheDocument();
  });

  it("tooltip renders nothing when inactive", () => {
    const { container } = render(
      <SignalDriverTooltip active={false} payload={[{ payload: { name: "x", value: 1 } }]} />
    );
    expect(container).toBeEmptyDOMElement();
  });
});
