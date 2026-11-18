import { useEffect, useId, useRef, type KeyboardEvent, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { ErrorBoundary } from "./ErrorBoundary";
import type { ScreenTab } from "../navigation";

export interface RoutedTab extends ScreenTab {
  /** Renders the tab's content. Called only for the active tab. */
  render: () => ReactNode;
}

/**
 * RoutedTabs — the tab strip for the Phase C2 tabbed screens (Strategies,
 * Pilots, Forecasts). The URL is the tab state: each tab's button navigates
 * to its own path, and the caller picks `activeId` from the route, so a tab
 * is deep-linkable, survives a reload, and the browser's Back button steps
 * back through tabs the operator clicked.
 *
 * - WAI-ARIA tabs pattern: role=tablist/tab/tabpanel, aria-selected,
 *   aria-controls/aria-labelledby, roving tabindex, and arrow-key navigation
 *   (Left/Right wrap, Home/End) with automatic activation. Arrow keys replace
 *   the history entry rather than pushing one per keystroke.
 * - Only the active tab is rendered, so an inactive tab's screen never mounts
 *   and never fetches.
 * - Each tab panel has its own ErrorBoundary keyed by tab, so a crash in one
 *   tab clears when the operator switches to another (App.tsx keys its outer
 *   boundary by route family, so the strip itself survives a tab switch and
 *   keeps keyboard focus).
 *
 * The tabbed screens render the existing screen components unchanged as tab
 * content; each brings its own title and TabGuide.
 */
export function RoutedTabs({
  label,
  tabs,
  activeId,
  testId,
}: {
  /** Accessible name of the tablist, e.g. "Strategies views". */
  label: string;
  tabs: readonly RoutedTab[];
  activeId: string;
  testId?: string;
}) {
  const navigate = useNavigate();
  const baseId = useId();
  const listRef = useRef<HTMLDivElement | null>(null);
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const active = tabs.find((t) => t.id === activeId) ?? tabs[0];
  const activeIndex = tabs.indexOf(active);
  const tabDomId = (id: string) => `${baseId}-tab-${id}`;
  const panelDomId = `${baseId}-panel`;

  // On a phone the strip scrolls sideways; keep the selected tab in view (a
  // deep link to the last tab would otherwise land with it clipped). Scrolls
  // only the strip, never the page. `.routed-tabs-list` is position:relative,
  // so offsetLeft is measured from the strip.
  useEffect(() => {
    const list = listRef.current;
    const el = refs.current[activeIndex];
    if (!list || !el) return;
    const left = el.offsetLeft;
    const right = left + el.offsetWidth;
    if (left < list.scrollLeft) list.scrollLeft = Math.max(0, left - 8);
    else if (right > list.scrollLeft + list.clientWidth) list.scrollLeft = right - list.clientWidth + 8;
  }, [activeIndex]);

  const onKeyDown = (e: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let next: number | null = null;
    if (e.key === "ArrowRight") next = (index + 1) % tabs.length;
    else if (e.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = tabs.length - 1;
    if (next === null) return;
    e.preventDefault();
    refs.current[next]?.focus();
    if (tabs[next].id !== active.id) navigate(tabs[next].to, { replace: true });
  };

  return (
    <div className="routed-tabs" data-testid={testId}>
      <div className="routed-tabs-bar">
        <div ref={listRef} className="segmented routed-tabs-list" role="tablist" aria-label={label}>
          {tabs.map((t, i) => {
            const selected = t.id === active.id;
            return (
              <button
                key={t.id}
                ref={(el) => {
                  refs.current[i] = el;
                }}
                type="button"
                role="tab"
                id={tabDomId(t.id)}
                aria-selected={selected}
                aria-controls={panelDomId}
                tabIndex={selected ? 0 : -1}
                className={selected ? "on" : ""}
                data-testid={testId ? `${testId}-tab-${t.id}` : undefined}
                onClick={() => {
                  if (!selected) navigate(t.to);
                }}
                onKeyDown={(e) => onKeyDown(e, i)}
              >
                {t.label}
              </button>
            );
          })}
        </div>
      </div>
      <div role="tabpanel" id={panelDomId} aria-labelledby={tabDomId(active.id)} className="routed-tabs-panel">
        <ErrorBoundary key={active.id}>{active.render()}</ErrorBoundary>
      </div>
    </div>
  );
}
