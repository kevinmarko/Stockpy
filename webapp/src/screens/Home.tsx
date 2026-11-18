import { useCustomViews, useHomeSlug } from "../customViews";
import { CustomView } from "./CustomView";
import { Dashboard } from "./Dashboard";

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
