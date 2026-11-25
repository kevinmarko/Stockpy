// Human-readable labels for the extended-hours paper skip/reject codes
// (execution/extended_quotes.py EXT_* constants) and the paper session values.
// One map, shared by the Paper Broker, Rule Tests and entry-decision panels.
// An unknown code is shown as-is, never guessed.
import type { PaperSession } from "../api/types";

export const EXT_REASON_LABELS: Record<string, string> = {
  ext_no_quote: "No extended-hours quote for this symbol",
  ext_stale_quote: "Extended-hours quote too old",
  ext_spread_too_wide: "Bid/ask spread too wide",
  ext_bad_quote: "Unusable quote (crossed, zero or missing bid/ask)",
  ext_fetch_failed: "Quote fetch failed",
  ext_fmp_unavailable: "FMP quotes unavailable",
  ext_prefetch_deadline: "Quote prefetch ran out of time",
  ext_not_fetched: "Quote not fetched this cycle",
  ext_wrong_session: "Order was for a different session",
  ext_no_book: "No quote book for this cycle",
  ext_window_unknown: "Session window could not be determined",
  ext_not_marketable: "Price moved past the limit",
  ext_not_limit: "Extended-hours orders must be LIMIT orders",
  ext_unknown_session: "Unknown paper session",
  ext_clock_failed: "Session clock unavailable",
  ext_multi_leg: "Multi-leg orders are not allowed in extended hours",
  ext_insufficient_funds: "Insufficient paper cash",
  ext_session_ended: "Extended session ended before the order",
  ext_unpriced: "No extended-hours price for the shadow leg",
  ext_quote_outage: "Live extended-hours quote outage (S3)",
};

/** Strips a "reason=" group prefix and a "live:" (S3 live-loop) prefix. */
function bareCode(code: string): string {
  let bare = code.startsWith("reason=") ? code.slice("reason=".length) : code;
  if (bare.startsWith("live:")) bare = bare.slice("live:".length);
  return bare;
}

/** "ext_spread_too_wide" -> "Bid/ask spread too wide"; also accepts "reason=ext_..." group names. */
export function describeExtReason(code: string | null | undefined): string {
  if (!code) return "—";
  return EXT_REASON_LABELS[bareCode(code)] ?? code;
}

export function isExtReason(code: string | null | undefined): boolean {
  if (!code) return false;
  return bareCode(code).startsWith("ext_");
}

/** Display label for a paper session. null = not recorded: "unknown", never "Regular". */
export function sessionLabel(session: PaperSession | null | undefined): string {
  switch (session) {
    case "pre":
      return "Pre-market";
    case "post":
      return "After-hours";
    case "regular":
      return "Regular";
    default:
      return "unknown";
  }
}
