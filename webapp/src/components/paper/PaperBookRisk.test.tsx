import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../../api/client";
import { MOCK_PAPER_BOOK_RISK as D } from "../../api/mock";
import { PaperBookRisk } from "./PaperBookRisk";

describe("PaperBookRisk", () => {
  beforeEach(() => vi.restoreAllMocks());

  it("shows the bets, the inactive limit and an unavailable factor with its reason", async () => {
    vi.spyOn(api, "getPaperBookRisk").mockResolvedValue(D);
    render(<PaperBookRisk />);
    expect(await screen.findByText("3.4")).toBeInTheDocument();
    expect(screen.getByText("4 of 39")).toBeInTheDocument();
    expect(screen.getByText(/2 not measurable/)).toBeInTheDocument();
    expect(screen.getByText("not active today")).toBeInTheDocument();
    const sens = within(screen.getByTestId("book-risk-sensitivities"));
    expect(sens.getByText("unavailable")).toBeInTheDocument();
    expect(sens.getByText("no HYG or IEF bars")).toBeInTheDocument();
    expect(sens.getByText(/too small to tell from zero/)).toBeInTheDocument();
    expect(within(screen.getByTestId("book-risk-sectors")).getByText("45%")).toBeInTheDocument();
  });

  it("says why when the book cannot be measured, and never prints a zero", async () => {
    vi.spyOn(api, "getPaperBookRisk").mockResolvedValue({
      ...D, positions: 0, gross_value: null, pct_of_equity: null, sectors: [], sensitivities: [], r_squared: null,
      independent_bets: null, groups: [], reason: "no open main_pipeline position",
      correlation_limit: { ...D.correlation_limit!, entries: 0, checked: 0, would_block: null, examples: [], reason: "no entries in the last 60 days" },
    });
    render(<PaperBookRisk />);
    expect(await screen.findByTestId("paper-book-risk-reason")).toHaveTextContent("no open main_pipeline position");
    expect(screen.getAllByText("unavailable").length).toBe(5);
    expect(screen.queryByText(/\$0/)).toBeNull();
  });

  it("shows a read failure", async () => {
    vi.spyOn(api, "getPaperBookRisk").mockResolvedValue({ ...D, error: "paper positions unreadable: locked" });
    render(<PaperBookRisk />);
    expect(await screen.findByTestId("paper-book-risk-error")).toHaveTextContent("locked");
  });
});
