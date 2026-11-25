/**
 * SessionTag -- a small pill for a paper session ("pre" | "post" | "regular").
 * Pre-market and After-hours get distinct hues, Regular is neutral, and a null
 * session is muted "unknown" (CONSTRAINT #4: not recorded is never "Regular").
 * The tooltip names where the reading came from and shows a session_error.
 */
import { memo } from "react";
import type { PaperSession, PaperSessionSource } from "../../api/types";
import { sessionLabel } from "../../lib/extReasons";
import { alpha, theme } from "../../theme";

const SOURCE_TEXT: Record<string, string> = {
  order_kind: "from the order's session tag",
  entry_snapshot: "from the entry snapshot",
  entry_order: "from the entry order's session tag",
  exit_context: "from the exit context",
  // "order_time" may arrive from the backend (session derived from the order time).
  order_time: "from the order time",
};

export function sessionSourceText(source: string | null | undefined): string {
  if (!source) return "source not recorded";
  return SOURCE_TEXT[source] ?? `source: ${source}`;
}

function tone(session: PaperSession | null | undefined): { fg: string; bg: string; border: string } {
  switch (session) {
    case "pre":
      return { fg: "var(--series-0)", bg: alpha("var(--series-0)", "26"), border: alpha("var(--series-0)", "66") };
    case "post":
      return { fg: "var(--series-1)", bg: alpha("var(--series-1)", "26"), border: alpha("var(--series-1)", "66") };
    case "regular":
      return { fg: theme.textSecondary, bg: "transparent", border: theme.border };
    default:
      return { fg: theme.textMuted, bg: "transparent", border: theme.border };
  }
}

export interface SessionTagProps {
  session: PaperSession | null | undefined;
  source?: PaperSessionSource | string | null;
  /** Backend's per-row note when the session could not be read. */
  error?: string | null;
  /** Optional lead-in, e.g. "opened in". */
  prefix?: string;
  testId?: string;
}

function SessionTagImpl({ session, source, error, prefix, testId }: SessionTagProps) {
  const c = tone(session);
  const label = sessionLabel(session);
  const known = session != null;
  const parts = [known ? `${label} session, ${sessionSourceText(source)}` : "Session not recorded"];
  if (error) parts.push(`Session error: ${error}`);
  return (
    <span
      data-testid={testId ?? "session-tag"}
      data-session={session ?? "unknown"}
      title={parts.join(". ")}
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 4,
        padding: "1px 8px",
        borderRadius: 999,
        fontSize: "var(--t-micro, 11px)",
        fontWeight: 600,
        whiteSpace: "nowrap",
        color: c.fg,
        background: c.bg,
        border: `1px solid ${c.border}`,
        fontStyle: known ? "normal" : "italic",
      }}
    >
      {prefix && <span style={{ fontWeight: 400, opacity: 0.85 }}>{prefix}</span>}
      {label}
      {error ? <span aria-hidden="true">!</span> : null}
    </span>
  );
}

export const SessionTag = memo(SessionTagImpl);
