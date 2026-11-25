import type { TradingSession } from "../api/types";
import { theme } from "../theme";

/**
 * Which trading session a paper order or trade was stamped in.
 *
 * The label comes from the backend (`shared/market_hours.py::classify_paper_session`,
 * which knows NYSE holidays and half days), read from the row's own timestamp. A null
 * session means the backend could not tell, so it renders "unavailable", never
 * "Regular" (CONSTRAINT #4: a gap is shown as a gap).
 */
export const SESSION_LABEL: Record<TradingSession, string> = {
  pre: "Pre-market",
  regular: "Regular",
  post: "After-hours",
  closed: "Market closed",
};

const SESSION_TIP: Record<TradingSession, string> = {
  pre: "Stamped in pre-market, 04:00-09:30 ET on an NYSE trading day.",
  regular: "Stamped in the regular session, 09:30-16:00 ET (13:00 on an NYSE half day).",
  post: "Stamped after hours, in the 4 hours after the close (16:00-20:00 ET, or 13:00-17:00 on a half day).",
  closed: "Stamped outside every session (overnight, a weekend or an NYSE holiday), e.g. a manual trade.",
};

const UNAVAILABLE_TIP =
  "The session can't be told for this row (no timestamp, or the NYSE calendar was unavailable to the backend).";

export function sessionLabel(session: TradingSession | null | undefined): string {
  return session ? SESSION_LABEL[session] : "unavailable";
}

export function SessionBadge({
  session,
  testId,
}: {
  session: TradingSession | null | undefined;
  testId?: string;
}) {
  const extended = session === "pre" || session === "post";
  const color =
    session == null ? theme.textMuted : extended ? theme.caution : session === "closed" ? theme.textMuted : theme.textSecondary;
  return (
    <span
      data-testid={testId}
      data-session={session ?? "unavailable"}
      title={session ? SESSION_TIP[session] : UNAVAILABLE_TIP}
      style={{
        display: "inline-block",
        whiteSpace: "nowrap",
        fontSize: 12,
        fontWeight: extended ? 600 : 400,
        color,
        border: extended ? `1px solid ${theme.caution}` : "1px solid transparent",
        borderRadius: 4,
        padding: extended ? "1px 6px" : "1px 0",
        fontStyle: session == null ? "italic" : "normal",
      }}
    >
      {sessionLabel(session)}
    </span>
  );
}
