# Dependency alerts: walkthrough
Updated: cross-spawn 7.0.6 -> 7.1.2 (widget build tooling, the one critical), react-router 8.3.0 -> 8.5.5
(the only runtime package), terser, minimatch, semver, ws. `npm audit` still reports parse5 via jsdom 25,
a test-only dependency whose fix is a breaking jsdom major; it is not among the GitHub alerts and is left.
