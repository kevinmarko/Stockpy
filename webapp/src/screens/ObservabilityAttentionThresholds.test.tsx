/**
 * sweep-fixes-webapp sw292: the attention strip must not read "All clear"
 * while GET /thresholds is loading or has failed (deriveAttentionItems does
 * not use thresholds).
 */
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Observability } from "./Observability";

vi.mock("../help/thresholds", async (orig) => {
  const real = await orig<typeof import("../help/thresholds")>();
  // A failed /thresholds fetch resolves null (the real loader's contract).
  return { ...real, loadThresholds: () => Promise.resolve(null) };
});

describe("Observability attention strip without thresholds", () => {
  afterEach(() => vi.restoreAllMocks());

  it("still lists real attention items when /thresholds failed", async () => {
    render(
      <MemoryRouter>
        <Observability />
      </MemoryRouter>
    );
    const items = await screen.findAllByTestId("attention-item");
    expect(items.length).toBeGreaterThan(0);
    expect(screen.queryByTestId("attention-strip-clear")).not.toBeInTheDocument();
  });
});
