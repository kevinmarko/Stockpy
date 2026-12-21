# Watch alert digest: walkthrough

**Problem.** The watch engine sent one ntfy push per alert. A burst of 20-60 alerts is normal at the first
regular-hours cycle (new prices), and was 63 on 2026-12-21 because of the xsec window bug. That burst went
out in about five seconds:
- ntfy's rate limit refused two pushes (HTTP 429);
- with LLM commentary on, each alert also made its own LLM call.

**Design.** Collapse at the source, between evaluation and dispatch, not inside the dispatcher. Then:
- the digest is an ordinary `WatchAlert`, so the outbox, `[Delayed]` retry and restart replay need no
  change;
- the watch state, which records the edges, is saved exactly as before;
- `run_watch_engine` still returns every evaluated alert, so its callers and log counts are unchanged.

**Honesty.** Every member symbol is named in its group line, up to 15, then "+N more". The first line gives
the total and the mix by rule type, so nothing is silently dropped. If building the digest fails for any
reason, the alerts go out one by one as before.

**LLM.** One commentary line on a list of 60 symbols would be noise, so a digest gets none. The
dispatcher counts it as template-only, not as a failed call.

**Verification.** 10 new tests, the 144 existing watch tests, and the settings/env_io/domain tests, plus the
quick gate (in the PR).
