import { Link } from "react-router";
import { api } from "../api/client";
import type { AdviceScorecard } from "../api/types";
import { useApi } from "../hooks/useApi";
import { theme } from "../theme";

/**
 * How past calls of this kind turned out, in one sentence, beside a new call.
 * The sentence is written by the backend (shared/advice_scorecard.py) so the
 * app and Claude's own tools quote the same record. A failed or older backend
 * shows nothing rather than a guess.
 */
export function AdviceTrackRecord({ action }: { action: string | null | undefined }) {
  const { data } = useApi<AdviceScorecard>(() => api.getAdviceScorecard(), []);
  const kind = action?.toUpperCase().includes("BUY") ? "BUY" : action?.toUpperCase();
  const summary =
    kind === "BUY" || kind === "SELL" || kind === "HOLD" ? data?.actions?.[kind]?.summary : undefined;
  if (!summary) return null;
  return (
    <p
      data-testid="advice-track-record"
      style={{ color: theme.textMuted, fontSize: "var(--t-caption)", lineHeight: 1.5, margin: "var(--s-2) 0 0" }}
    >
      {summary} <Link to="/strategies/calibration">Scorecard</Link>
    </p>
  );
}
