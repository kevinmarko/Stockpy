import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { SessionTag } from "./SessionTag";

describe("SessionTag", () => {
  it.each([
    ["pre", "Pre-market"],
    ["post", "After-hours"],
    ["regular", "Regular"],
  ] as const)("labels %s as %s", (session, label) => {
    render(<SessionTag session={session} source="order_kind" />);
    expect(screen.getByTestId("session-tag")).toHaveTextContent(label);
    expect(screen.getByTestId("session-tag")).toHaveAttribute("data-session", session);
  });

  it("null renders 'unknown', never 'Regular'", () => {
    render(<SessionTag session={null} />);
    const tag = screen.getByTestId("session-tag");
    expect(tag).toHaveTextContent("unknown");
    expect(tag).not.toHaveTextContent("Regular");
    expect(tag).toHaveAttribute("title", "Session not recorded");
  });

  it("undefined is also unknown", () => {
    render(<SessionTag session={undefined} />);
    expect(screen.getByTestId("session-tag")).toHaveTextContent("unknown");
  });

  it("tooltip names the source", () => {
    const { rerender } = render(<SessionTag session="pre" source="entry_snapshot" />);
    expect(screen.getByTestId("session-tag").getAttribute("title")).toContain("from the entry snapshot");
    rerender(<SessionTag session="post" source="order_kind" />);
    expect(screen.getByTestId("session-tag").getAttribute("title")).toContain("from the order's session tag");
    rerender(<SessionTag session="post" source="order_time" />);
    expect(screen.getByTestId("session-tag").getAttribute("title")).toContain("from the order time");
  });

  it("shows a session_error in the tooltip", () => {
    render(<SessionTag session={null} error="snapshot JSON unreadable" />);
    expect(screen.getByTestId("session-tag").getAttribute("title")).toContain("Session error: snapshot JSON unreadable");
  });

  it("renders a prefix", () => {
    render(<SessionTag session="pre" prefix="opened in" />);
    expect(screen.getByTestId("session-tag")).toHaveTextContent("opened in");
  });
});
