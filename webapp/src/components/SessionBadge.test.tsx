import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { SessionBadge, sessionLabel } from "./SessionBadge";

describe("SessionBadge", () => {
  it.each([
    ["pre", "Pre-market"],
    ["regular", "Regular"],
    ["post", "After-hours"],
    ["closed", "Market closed"],
  ] as const)("labels %s as %s", (session, label) => {
    render(<SessionBadge session={session} testId="b" />);
    expect(screen.getByTestId("b")).toHaveTextContent(label);
    expect(screen.getByTestId("b")).toHaveAttribute("data-session", session);
  });

  it("an unknown session is 'unavailable', never assumed regular", () => {
    render(<SessionBadge session={null} testId="b" />);
    expect(screen.getByTestId("b")).toHaveTextContent("unavailable");
    expect(screen.getByTestId("b")).not.toHaveTextContent("Regular");
    expect(screen.getByTestId("b").getAttribute("title")).toMatch(/can't be told/);
    expect(sessionLabel(undefined)).toBe("unavailable");
  });
});
