# Nightly run on a second Mac: walkthrough

What it does and how to set it up: `docs/RUNBOOK.md` 5.1b, "On a second Mac". Design: the plan next to this file.

Two independent reviews raised 15 findings; all were fixed. The ones that shaped the design:

- The setup guide's key check could look fine with an unrestricted key. It now has one accepted answer.
- A Mac that reports always updates first, so it cannot report passes on old code by a missed setting.
- A second run started during a first one stops at once and leaves the first one's marker and result alone.
- The update fetches `main` by an explicit refspec: a single-branch clone kept a stale `origin/main` and passed.
- No free text from a report reaches the app (one bad character made the whole route a 500), and one unreadable
  field rejects the report instead of being dropped.
- A red run stays named until something passes after it; a pass beside a recent red is amber; a second Mac that
  stops reporting stays visible with its age.

Not tested here: macOS itself, launchd, or a real ssh connection. The first run on the second Mac is that test.
