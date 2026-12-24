import type { CSSProperties } from "react";
import { theme } from "../../theme";

/** An inline "what is this" trigger: reads as underlined text, not as a raw browser button. */
export const TIP_TRIGGER: CSSProperties = {
  background: "none",
  border: "none",
  borderBottom: `1px dotted ${theme.textMuted}`,
  padding: 0,
  font: "inherit",
  color: "inherit",
  cursor: "help",
};
