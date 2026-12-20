# Batch review 30 fixes: walkthrough

**What was reviewed:** six changes, by five Sonnet reviewers given the code only. #1720 was this session's own
work, so its reviewer got the diff and the claims to test, not the author's reasoning.

**Result:** 24 findings: 10 fixed, 6 open, 8 not bugs, none important.

**The one behaviour change, br008.** #1719 kept failed watch pushes for retry only on the background path. The
live daemon uses the synchronous path unless LLM commentary is configured, so failures were still lost there. Now
a failed synchronous push goes through the same outbox and kept-set route, under the same 24 h expiry.

**Honesty fixes:**
- **br002:** no more fabricated 0.0 live equity.
- **br003:** cost-valued marks are labelled.
- **br010:** an L11 fetch failure is no longer counted as "no facts", and the STOP verdict is marked provisional.

**Measurement fixes in the dividend-rescale shadow (br004-br007):** the phase-2 numbers count only real rescales,
and the headline is the every_bar share.

**Verification:** see the PR's gate table.
