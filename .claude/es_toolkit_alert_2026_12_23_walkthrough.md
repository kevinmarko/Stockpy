# Walkthrough: es-toolkit and hono dependency alerts

- **es-toolkit** reaches the webapp only through recharts. The advisory is in `compat`'s `template`; recharts
  3.10.1 imports other `compat` helpers but not that one, so the flaw was not reachable from this app. Updated
  anyway with `npm update es-toolkit --package-lock-only`.
- **hono** is a development peer dependency of the widget bundler. Its entry is set to 4.13.26 with the
  registry's tarball URL and integrity, rather than 4.13.28, which was one day old.
- `npm ci && npm run build` in `mcp_widgets/build` leaves the vendor bundle byte-identical.
- Browser pass (Vite mock app, Playwright, 20 routes): 33 chart surfaces drawn, no console or page errors.
- `npm audit` still reports `parse5` through `jsdom` (test-only, needs a breaking major), as #1764 noted.
