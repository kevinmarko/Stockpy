/** A payload that carries a stored action and, from newer backends, its headline. */
export interface AdviceCall {
  action: string | null;
  headline?: string | null;
}

/**
 * What to print for a call: the backend's headline (shared/advice_label.py), or
 * the action when there is none (an older snapshot). `action` itself is never
 * changed, so filters and links keep working on BUY / SELL / HOLD.
 */
export function shownAction(call: AdviceCall): string | null {
  return call.headline || call.action;
}

/** True for a BUY that isn't proven, or is sized at 0%. */
export function isWatchOnly(call: AdviceCall): boolean {
  return !!call.headline?.startsWith("Watch only");
}
