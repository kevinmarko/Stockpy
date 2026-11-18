import type { ReactNode } from "react";
import { theme } from "../theme";
import { InfoTip } from "./ui";

/**
 * A small round "?" that opens a tap-to-open InfoTip — the same trigger look
 * Mission Control's SectionHeading uses for its glossary help, as one reusable
 * piece for card headings.
 */
export function HelpTip({ ariaLabel, content }: { ariaLabel: string; content: ReactNode }) {
  return (
    <InfoTip
      ariaLabel={ariaLabel}
      content={content}
      triggerStyle={{
        background: "none",
        border: `1px solid ${theme.border}`,
        borderRadius: "50%",
        width: 18,
        height: 18,
        lineHeight: "16px",
        fontSize: "var(--t-micro)",
        color: theme.textMuted,
        cursor: "pointer",
        padding: 0,
        flexShrink: 0,
      }}
    >
      ?
    </InfoTip>
  );
}
