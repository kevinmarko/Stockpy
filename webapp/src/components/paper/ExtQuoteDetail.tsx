/**
 * ExtQuoteDetail -- the bid/ask an extended-hours paper fill used. Every null
 * field renders "—"; with no quote it says so plainly. Nothing is derived or
 * guessed (CONSTRAINT #4).
 */
import { memo } from "react";
import type { PaperExtQuote, PaperSession } from "../../api/types";
import { fmtDateTime, fmtNum, fmtUsd } from "../../format";
import { theme } from "../../theme";

export const NO_EXT_QUOTE_TEXT = "No extended-hours quote recorded (regular-session fill or not recorded)";
export const REGULAR_FILL_NO_QUOTE_TEXT = "Regular-session fill: no bid/ask quote is recorded";
export const NO_EXT_QUOTE_UNRECORDED_TEXT = "No extended-hours quote recorded (session not recorded)";
export const EXT_ROW_NO_QUOTE_TEXT =
  "No extended-hours quote recorded on this order (a closing fill's quote is on its closed trade)";

const DASH = "—";

function num(v: number | null | undefined, digits: number, suffix = ""): string {
  if (v == null || !Number.isFinite(v)) return DASH;
  return `${fmtNum(v, digits)}${suffix}`;
}

function usd(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return DASH;
  return fmtUsd(v);
}

export interface ExtQuoteDetailProps {
  quote: PaperExtQuote | null | undefined;
  /** Order side; unused for the text (an order row cannot tell whether it closes a position). */
  side?: "BUY" | "SELL" | null;
  /** True when the row is an extended-hours one (pre/post). Used for the SELL pointer only. */
  extended?: boolean;
  title?: string;
  /** Set when the quote lookup failed: shown instead of any "no quote" text. */
  error?: string | null;
  /** The row's session: tells a regular fill (no quote expected) from an unrecorded one. */
  session?: PaperSession | null;
}

function ExtQuoteDetailImpl({ quote, extended, title, error, session }: ExtQuoteDetailProps) {
  if (!quote) {
    return (
      <div data-testid="ext-quote-empty" style={{ color: theme.textSecondary, fontSize: 13 }}>
        {title && <strong style={{ color: theme.textPrimary, marginRight: 6 }}>{title}</strong>}
        {error
          ? `Quote lookup failed: ${error}`
          : extended
            ? EXT_ROW_NO_QUOTE_TEXT
            : session === "regular"
              ? REGULAR_FILL_NO_QUOTE_TEXT
              : session === null
                ? NO_EXT_QUOTE_UNRECORDED_TEXT
                : NO_EXT_QUOTE_TEXT}
      </div>
    );
  }
  const fillSide = quote.fill_side === "ask" ? "ask (buy)" : quote.fill_side === "bid" ? "bid (sell)" : DASH;
  const items: [string, string][] = [
    ["Bid", usd(quote.bid)],
    ["Ask", usd(quote.ask)],
    ["Bid size", num(quote.bid_size, 0)],
    ["Ask size", num(quote.ask_size, 0)],
    ["Spread", num(quote.spread_bps, 1, " bps")],
    ["Quote age", num(quote.quote_age_s, 1, " s")],
    ["Quote time", quote.quote_ts ? fmtDateTime(quote.quote_ts) : DASH],
    ["Limit price", usd(quote.limit_price)],
    ["Fill side", fillSide],
    ["Qty / touch size", num(quote.qty_over_touch_size, 2, "x")],
  ];
  return (
    <div data-testid="ext-quote-detail">
      {title && <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>{title}</div>}
      <dl
        style={{
          margin: 0,
          display: "grid",
          gridTemplateColumns: "repeat(auto-fill, minmax(140px, 1fr))",
          gap: "6px 16px",
        }}
      >
        {items.map(([k, v]) => (
          <div key={k}>
            <dt style={{ fontSize: 11, color: theme.textMuted }}>{k}</dt>
            <dd style={{ margin: 0, fontSize: 13, fontVariantNumeric: "tabular-nums" }} data-testid={`ext-quote-${k.toLowerCase().replace(/[^a-z]+/g, "-")}`}>
              {v}
            </dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

export const ExtQuoteDetail = memo(ExtQuoteDetailImpl);
