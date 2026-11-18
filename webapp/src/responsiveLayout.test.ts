/**
 * responsiveLayout.test.ts — the .split-* layout classes in index.css stay MOBILE-FIRST.
 *
 * jsdom has no layout engine, so a test cannot measure whether a page overflows at 390px.
 * What it can pin is the stylesheet's shape, which is exactly what regressed: a fixed-width
 * rail / two fixed columns outside a min-width media query. Found by a browser audit that
 * loaded all 54 routes at 390px: 17 of them scrolled sideways, all of them because a layout
 * that only works on a wide screen was written as an inline style with no breakpoint.
 *
 * (Re-measure for real with `npm run dev` and a phone-width browser; see /verify-webapp.)
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

// Read from disk, not `import css from "./index.css?raw"`: vitest stubs CSS imports to "".
// process.cwd() is the webapp directory (same convention as UniverseCoverage.test.tsx).
const css = readFileSync(resolve(process.cwd(), "src/index.css"), "utf-8");

/** Body of the first `selector {` rule in the file (the base, un-queried rule). */
function baseRule(selector: string): string {
  const m = new RegExp(`(?:^|\\n)${selector.replace(/[.>]/g, "\\$&")}\\s*\\{([^}]*)\\}`).exec(css);
  if (!m) throw new Error(`no base rule for ${selector} in index.css`);
  return m[1];
}

/** Body of `selector` inside the 768px min-width media block that holds the .split rules. */
function wideRule(selector: string): string {
  const block = /@media \(min-width: 768px\)\s*\{\s*\.split-pane[\s\S]*?\n\}\n/.exec(css);
  if (!block) throw new Error("no (min-width: 768px) block containing .split-pane in index.css");
  const m = new RegExp(`${selector.replace(/[.>]/g, "\\$&")}\\s*\\{([^}]*)\\}`).exec(block[0]);
  if (!m) throw new Error(`no ${selector} rule inside the 768px block`);
  return m[1];
}

describe("index.css split layouts are mobile-first", () => {
  it(".split-pane is a column by default and a row only from 768px", () => {
    expect(baseRule(".split-pane")).toMatch(/flex-direction:\s*column/);
    expect(wideRule(".split-pane")).toMatch(/flex-direction:\s*row/);
  });

  it("the rail has no fixed width, and is not sticky, until 768px", () => {
    const base = baseRule(".split-rail");
    expect(base).not.toMatch(/(^|[;\s])width\s*:/);
    expect(base).not.toMatch(/position\s*:\s*sticky/);
    const wide = wideRule(".split-rail");
    expect(wide).toMatch(/width:\s*250px/);
    expect(wide).toMatch(/flex-shrink:\s*0/);
  });

  it(".split-cols is one shrinkable column by default and two from 768px", () => {
    // minmax(0, 1fr), not a bare 1fr: a bare 1fr cannot shrink below its content's min width.
    expect(baseRule(".split-cols")).toMatch(/grid-template-columns:\s*minmax\(0,\s*1fr\)\s*;/);
    expect(wideRule(".split-cols")).toMatch(/repeat\(2,\s*minmax\(0,\s*1fr\)\)/);
  });

  it("on a phone the rail links are ONE horizontally scrollable strip, not wrapping pills", () => {
    // Wrapped pills took several rows above the form on every Settings sub-page.
    const rail = baseRule(".split-rail");
    expect(rail).toMatch(/flex-direction:\s*column/); // heading on its own row above the strip
    expect(rail).not.toMatch(/flex-wrap\s*:\s*wrap/);
    const strip = baseRule(".split-rail-links");
    expect(strip).toMatch(/flex-wrap:\s*nowrap/);
    expect(strip).toMatch(/overflow-x:\s*auto/);
    const link = baseRule(".split-rail-links > a");
    expect(link).toMatch(/flex:\s*0\s+0\s+auto/);
    expect(link).toMatch(/white-space:\s*nowrap/);
    // ...and from 768px it is the original column of links.
    expect(wideRule(".split-rail-links")).toMatch(/flex-direction:\s*column/);
    expect(wideRule(".split-rail-links")).toMatch(/overflow:\s*visible/);
  });

  it("the sticky desktop rail is capped to the viewport and scrolls inside itself", () => {
    // A sticky box taller than a short (landscape-phone) viewport cannot scroll on its own.
    const wide = wideRule(".split-rail");
    expect(wide).toMatch(/position:\s*sticky/);
    expect(wide).toMatch(/max-height:\s*calc\(100vh\s*-\s*2\s*\*\s*var\(--s-4\)\)/);
    expect(wide).toMatch(/max-height:\s*calc\(100dvh\s*-\s*2\s*\*\s*var\(--s-4\)\)/);
    expect(wide).toMatch(/overflow-y:\s*auto/);
  });
});

describe("index.css .var-es-table (VaR/ES positions) is mobile-first", () => {
  /** Body of `selector` inside the 520px container block that restores the table. */
  function varEsWideRule(selector: string): string {
    const block = /@container \(min-width: 520px\)\s*\{\s*\.var-es-table\s*\{[\s\S]*?\n\}\n/.exec(css);
    if (!block) throw new Error("no @container (min-width: 520px) block starting with .var-es-table in index.css");
    const m = new RegExp(`${selector.replace(/[.>]/g, "\\$&")}\\s*\\{([^}]*)\\}`).exec(block[0]);
    if (!m) throw new Error(`no ${selector} rule inside the .var-es-table 768px block`);
    return m[1];
  }

  it("the switch keys on the card's own width (a container query), not the window", () => {
    // From 768px the sidebar leaves the card ~454px wide until ~850px, so a 768px
    // media query brought the clipped table back on tablets (browser-measured).
    expect(baseRule(".var-es-table-wrap")).toMatch(/container-type:\s*inline-size/);
    expect(/@media \(min-width: 768px\)\s*\{\s*\.var-es-table\s*\{/.test(css)).toBe(false);
  });

  it("on a phone each row is a two-column card, not a 520px table", () => {
    expect(baseRule(".var-es-table tr")).toMatch(/display:\s*grid/);
    expect(baseRule(".var-es-table tr")).toMatch(/repeat\(2,\s*minmax\(0,\s*1fr\)\)/);
    // The 520px minimum that forced sideways scrolling belongs to the wide layout only.
    expect(baseRule(".var-es-table,\n.var-es-table tbody")).not.toMatch(/min-width/);
    expect(varEsWideRule(".var-es-table")).toMatch(/min-width:\s*520px/);
  });

  it("VaR and ES come first after the symbol on a phone", () => {
    expect(baseRule(".var-es-table .var-es-sym")).toMatch(/grid-column:\s*1\s*\/\s*-1/);
    const order = (cls: string) => Number(/order:\s*(\d+)/.exec(css.split(`.var-es-table .${cls} {`)[1] ?? "")?.[1]);
    expect(order("var-es-var")).toBeLessThan(order("var-es-value"));
    expect(order("var-es-es")).toBeLessThan(order("var-es-value"));
  });

  it("the header row is visually hidden on a phone (kept for screen readers) and a real table header from 768px", () => {
    const thead = baseRule(".var-es-table thead");
    expect(thead).not.toMatch(/display:\s*none/);
    expect(thead).toMatch(/clip:/);
    expect(varEsWideRule(".var-es-table thead")).toMatch(/display:\s*table-header-group/);
    expect(varEsWideRule(".var-es-table tr")).toMatch(/display:\s*table-row/);
  });

  it("from 768px the number cells are restored too, at the phone rule's specificity", () => {
    // The phone rule names `td.num` (to beat `.table .num`'s right-align). A plain
    // `td` restore loses to it, which stacked every number into one column on
    // desktop (caught by the 2026-11-18 browser check, not by jsdom).
    expect(varEsWideRule(".var-es-table td,\n  .var-es-table td.num")).toMatch(/display:\s*table-cell/);
    const align = /\.var-es-table td\.num\s*\{\s*text-align:\s*right;\s*\}/;
    expect(align.test(css)).toBe(true);
  });
});
