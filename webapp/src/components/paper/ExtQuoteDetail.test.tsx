import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { PaperExtQuote } from "../../api/types";
import { ExtQuoteDetail } from "./ExtQuoteDetail";

const FULL: PaperExtQuote = {
  bid: 99.9, ask: 100.1, bid_size: 200, ask_size: 300, quote_ts: "2026-11-24T21:00:00Z", quote_age_s: 4.2,
  spread_bps: 20, limit_price: 100.25, fill_side: "ask", qty_over_touch_size: 0.5,
};

describe("ExtQuoteDetail", () => {
  it("renders every field of a full quote", () => {
    render(<ExtQuoteDetail quote={FULL} />);
    expect(screen.getByTestId("ext-quote-bid")).toHaveTextContent("$99.90");
    expect(screen.getByTestId("ext-quote-ask")).toHaveTextContent("$100.10");
    expect(screen.getByTestId("ext-quote-spread")).toHaveTextContent("20.0 bps");
    expect(screen.getByTestId("ext-quote-quote-age")).toHaveTextContent("4.2 s");
    expect(screen.getByTestId("ext-quote-limit-price")).toHaveTextContent("$100.25");
    expect(screen.getByTestId("ext-quote-fill-side")).toHaveTextContent("ask");
  });

  it("null fields render an em dash, never 0", () => {
    const empty: PaperExtQuote = {
      bid: null, ask: null, bid_size: null, ask_size: null, quote_ts: null, quote_age_s: null,
      spread_bps: null, limit_price: null, fill_side: null, qty_over_touch_size: null,
    };
    render(<ExtQuoteDetail quote={empty} />);
    const detail = screen.getByTestId("ext-quote-detail");
    const dds = detail.querySelectorAll("dd");
    expect(dds.length).toBe(10);
    dds.forEach((dd) => expect(dd).toHaveTextContent("—"));
    expect(detail).not.toHaveTextContent("0");
  });

  it("a non-finite number is also an em dash", () => {
    render(<ExtQuoteDetail quote={{ ...FULL, bid: Number.NaN, spread_bps: Number.POSITIVE_INFINITY }} />);
    expect(screen.getByTestId("ext-quote-bid")).toHaveTextContent("—");
    expect(screen.getByTestId("ext-quote-spread")).toHaveTextContent("—");
  });

  it("says so plainly when there is no quote", () => {
    render(<ExtQuoteDetail quote={null} />);
    expect(screen.getByTestId("ext-quote-empty")).toHaveTextContent(
      "No extended-hours quote recorded (regular-session fill or not recorded)"
    );
  });

  it("an extended BUY with no quote is not called a regular-session fill; isClosing shows the pointer", () => {
    const { rerender } = render(<ExtQuoteDetail quote={null} side="BUY" extended session="post" />);
    expect(screen.getByTestId("ext-quote-empty")).toHaveTextContent("No extended-hours quote recorded for this fill");
    expect(screen.getByTestId("ext-quote-empty")).not.toHaveTextContent("regular-session");
    rerender(<ExtQuoteDetail quote={null} side="BUY" extended isClosing session="post" />);
    expect(screen.getByTestId("ext-quote-empty")).toHaveTextContent("exit quote: see the closed trade");
  });

  it("an extended SELL order points at the closed trade", () => {
    render(<ExtQuoteDetail quote={null} side="SELL" extended />);
    expect(screen.getByTestId("ext-quote-empty")).toHaveTextContent("exit quote: see the closed trade");
  });

  it("a regular SELL order gets the plain no-quote text", () => {
    render(<ExtQuoteDetail quote={null} side="SELL" extended={false} />);
    expect(screen.getByTestId("ext-quote-empty")).toHaveTextContent("No extended-hours quote recorded");
  });

  it("a lookup error replaces the no-quote text", () => {
    render(<ExtQuoteDetail quote={null} error="db locked" session="post" />);
    const el = screen.getByTestId("ext-quote-empty");
    expect(el).toHaveTextContent("Quote lookup failed: db locked");
    expect(el).not.toHaveTextContent("No extended-hours quote recorded");
  });

  it("a regular-session fill says no quote is recorded", () => {
    render(<ExtQuoteDetail quote={null} session="regular" />);
    expect(screen.getByTestId("ext-quote-empty")).toHaveTextContent("Regular-session fill: no bid/ask quote is recorded");
  });

  it("an unrecorded session says so", () => {
    render(<ExtQuoteDetail quote={null} session={null} />);
    expect(screen.getByTestId("ext-quote-empty")).toHaveTextContent("No extended-hours quote recorded (session not recorded)");
  });
});
