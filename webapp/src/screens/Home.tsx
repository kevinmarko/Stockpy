import { useCustomViews, useHomeSlug } from "../customViews";
import { lazyNamed } from "../lazyScreen";
import { Dashboard } from "./Dashboard";

// Only rendered when a saved view is set as home, so its code (and the widget
// registry it pulls in) stays out of the entry chunk for everyone else.
const CustomView = lazyNamed(() => import("./CustomView"), "CustomView");

/**
 * `/` — the operator's home. Renders the saved custom view chosen with "Set
 * as home" (customViews.ts `homeSlug`) while that view still exists;
 * otherwise — nothing chosen, or the chosen view was deleted/renamed — the
 * Today cockpit. The Today cockpit stays reachable at `/today` either way.
 */
export function Home() {
  const homeSlug = useHomeSlug();
  const { views } = useCustomViews();
  const homeView = homeSlug ? views.find((v) => v.slug === homeSlug) : undefined;
  if (homeView) return <CustomView slug={homeView.slug} />;
  return <Dashboard />;
}
