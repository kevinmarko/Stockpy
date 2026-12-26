# Paper lab wave 5 (L18 to L20): walkthrough

Backtest only. Nothing here trades, on paper or for real. No real return, count or score was computed while building.

## What was built

| Group | Treatment | Score (best first) | Ranked |
|---|---|---|---|
| L18 | `cash_profitable` | cash operating profit over assets | within sectors |
| L19 | `falling_volume` | steadiest five-year fall in monthly volume | across the pool |
| L20 | `profitable_low_issuance` | average rank of gross profitability and low five-year share growth | within sectors |

All three run on `validation/lab_recipe.py`, against `ranked_pool`: every name the rule could rank that day. The recipe
owns the schedule, the band, the control, the coverage table and the STOP; a group is one `Recipe` plus one scorer.
`scripts/lab_backtest.py::run_wave5` reuses wave 3's report, freeze and refusal code. L1 to L17 are untouched.

## What the reviews found, and the outcome

| Finding | Outcome |
|---|---|
| L18 and L20 shared one filings cache: one group's fetch could block the other's read for good (both reviewers) | separate caches; L20 copies L18's |
| L20: score ties were split by floating-point noise | exact rank sums |
| L18: G&A alone replaced a full SG&A figure when one quarter fresher | dated rule note, then fixed |
| L18: a line tagged only in the annual report counted as zero at mid-year | dated rule note, then fixed |
| L20: a split before a name's own first bar passed as issuance | `no_split_data`, as L11's rule says |
| A reader fault would look like thin coverage and freeze a STOP | a pass with over 1% `error` names is refused |
| L18's input floor passed on share counts alone | counts only the figures L18 reads |
| L19 assumed the vendor's volume is as traded, with nothing checking it | each pass measures it on the splits in the data and is refused if it looks adjusted |
| L18: last year's SG&A of a 52-week filer barred this year's G&A alone | the test runs from the period's own start |
| An unreadable filer was counted but never named | logged once per name |
| IFRS filers in L20, large spin-offs in L19 | written down in the study files |

The first review round covered the scores and the runner; the second covered the finished change. Neither found a
lookahead or a change to L1 to L17. The shortcut that skips replaced filings was compared with the plain readers on about
604,000 random made-up cases with no difference.

## Known limits

- The three ideas came from a screen of 206 published signals on the same years. A pass is weaker evidence than its p value.
- L18 may be stopped by its own coverage rule: many companies do not tag every line it needs.
- L20 combines two things the lab already tested, on largely the same data. It was built by operator decision.
- Paper sleeves would need a further decision: $20,000 is unassigned, enough for four arms, and three groups need six.

## L18 label amendment (2026-12-26)

A rehearsed coverage count (no return or score) showed that L18 would have stopped for good at its first nightly pass, partly
because it did not read some standard revenue and cost labels. The operator asked for the labels to be added. The rule, its
tightening after review and its known gaps are dated notes in the study file, each committed before the coverage with the
new labels was counted. Every threshold is unchanged.

- The new labels are a strict fallback: a name the registered labels rank keeps its score (checked on 6,524 made-up cases).
- A partial cost line must not pass for the whole: three named guards, and the costs must explain 90% of total costs.
- The filings caches of L18 and L20 are now `v2`, so a file trimmed to the first label list is never reused.
- L20 and SNEQR read the same labels as before.
