import { lazy, Suspense, type ComponentType, type ReactNode } from "react";
import { Loading } from "./components/ui";

/**
 * Route-level code splitting: wrap a module's *named* component export in
 * `React.lazy` + its own `<Suspense>` so the screen's code (and any heavy
 * library only it uses) ships in its own chunk, fetched the first time the
 * route renders instead of in the entry bundle.
 *
 * Each lazy component carries its own Suspense boundary (rather than one
 * around `<Routes>`) so a lazy child of a layout route — e.g. a Settings
 * sub-page inside `SettingsLayout` — only swaps the child's area for the
 * skeleton while it loads, never the whole layout.
 *
 * `fallback` defaults to the shared `<Loading />` skeleton screens already
 * show while their data loads; overlays that render nothing until opened
 * pass `null`.
 */
export function lazyNamed<M extends Record<K, ComponentType<never>>, K extends keyof M & string>(
  load: () => Promise<M>,
  name: K,
  fallback: ReactNode = <Loading />,
): M[K] {
  const Lazy = lazy(() => load().then((m) => ({ default: m[name] as ComponentType<unknown> })));
  function LazyComponent(props: object) {
    return (
      <Suspense fallback={fallback}>
        <Lazy {...props} />
      </Suspense>
    );
  }
  LazyComponent.displayName = `Lazy(${name})`;
  return LazyComponent as unknown as M[K];
}
