/** Shared, locale-aware formatting helpers. */

export function fmtUsd(v: number | null | undefined, opts?: { compact?: boolean }): string {
  if (v == null || Number.isNaN(v)) return "—";
  if (opts?.compact && Math.abs(v) >= 1000) {
    return new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: "USD",
      notation: "compact",
      maximumFractionDigits: 1,
    }).format(v);
  }
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 2,
  }).format(v);
}

export function fmtPct(
  v: number | null | undefined,
  digits = 1,
  { fromFraction = false, signed = false } = {}
): string {
  if (v == null || Number.isNaN(v)) return "—";
  const val = fromFraction ? v * 100 : v;
  const s = `${val.toFixed(digits)}%`;
  return signed && val > 0 ? `+${s}` : s;
}

export function fmtNum(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(v)) return "—";
  return v.toFixed(digits);
}

/** Rendered in place of a single-trial PBO (see `isSingleTrialPbo`). */
export const PBO_SINGLE_TRIAL_TEXT = "— (single trial)";

/**
 * True when a record's PBO is the single-trial 0.0 convention, not a
 * measurement (`pbo_basis === "single_trial"`, validation/pbo_basis.py).
 * The gate still passes it; screens must not show it as 0.00.
 *
 * `value` is required and checked first: a null/NaN PBO is unmeasured and
 * failed the gate closed, so it is never the passing single-trial convention
 * (batch review 13, br012), whatever `basis` says.
 */
export function isSingleTrialPbo(
  basis: string | null | undefined,
  value: number | null | undefined
): boolean {
  if (value == null || !Number.isFinite(value)) return false;
  return basis === "single_trial";
}

/**
 * PBO for display: "—" when missing or non-finite (checked first, whatever
 * the basis), "— (single trial)" for a single-trial record's finite
 * convention value, else the number. `basis` null or absent means unknown
 * and leaves the number as recorded.
 */
export function fmtPbo(
  v: number | null | undefined,
  basis: string | null | undefined,
  digits = 2,
  { asPct = false }: { asPct?: boolean } = {}
): string {
  if (v == null || !Number.isFinite(v)) return "—";
  if (isSingleTrialPbo(basis, v)) return PBO_SINGLE_TRIAL_TEXT;
  return asPct ? fmtPct(v, digits, { fromFraction: true }) : fmtNum(v, digits);
}

export function fmtSignedUsd(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return "—";
  const s = fmtUsd(Math.abs(v));
  return v < 0 ? `-${s}` : `+${s}`;
}

export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  // Render the calendar date embedded in the ISO string itself, not the
  // host machine's local calendar date. Both real call sites (Models.tsx's
  // `trained_date`, charts.tsx's `CurvePoint.date`) pass date-only strings
  // like "2026-03-15", which the spec parses as UTC midnight — without
  // `timeZone: "UTC"` here, `toLocaleDateString` re-renders that instant in
  // the browser's local zone, silently shifting the displayed day back one
  // for every user in a UTC-negative timezone (all of the US).
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
}

export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  // If the ISO string contains a time (e.g. has 'T' and isn't just YYYY-MM-DD)
  // then format with time, otherwise just date.
  if (iso.includes("T")) {
    return d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
}


export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return "unknown";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "unknown";
  const mins = Math.round((Date.now() - then) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.round(hrs / 24)}d ago`;
}

/**
 * Same bucketing as `timeAgo`, but for an API that already returns an age in
 * RAW SECONDS (e.g. GET /automation/status's `snapshot_age_seconds`) rather
 * than an ISO timestamp to diff against "now" — the Settings screen's
 * pipeline-status fields are shaped this way so the server's clock, not the
 * browser's, is the source of truth for "how long ago".
 */
export function fmtAge(seconds: number | null | undefined): string {
  if (seconds == null || Number.isNaN(seconds)) return "unknown";
  const mins = Math.round(seconds / 60);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.round(hrs / 24)}d ago`;
}
