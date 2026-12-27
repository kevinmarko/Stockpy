# News lexicon: "guidance" overlap and missing verb forms

**Scope:** the keyword fallback in `signals/news_catalyst.py` (`_lexicon_sentiment`). It scores headlines only when FinBERT is
disabled, not installed, or fails. The FinBERT path, weights, sizing and order code are unchanged.

**Problem.** "guidance" was in both `_POSITIVE_WORDS` and `_NEGATIVE_WORDS`, so it counted once each way and diluted the verb.
Several third-person verbs were missing ("raises", "withdraws", "falls", "surges", ...).

| Headline | Before | After |
|---|---|---|
| Company raises guidance | 0 | +1 |
| Company cuts guidance | -0.33 | -1 |
| Company withdraws guidance | 0 | -1 |
| Oil price drops help airline | 0 | -1 (wrong: no context, a known limit) |

**Change.** "guidance" removed from both lists; five positive and seven negative verb forms added. No default setting changed.

**Not done.** Hyphenated words are still one token. Splitting them would score "debt-free" as -1.

**How it was made.** First draft by a local model through aider; its claim that all cases passed was wrong, and tests were added.
There was no separate implementation plan or task tracker.

**Tests.** `tests/test_news_catalyst.py`: guidance headlines, each added verb form, and a check that the lists never overlap.
**Docs.** `docs/signals/news_catalyst.md`, "FinBERT vs Lexicon Fallback".
