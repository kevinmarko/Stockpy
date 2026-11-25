# Paper lab L5-L9 registration: implementation plan

Branch `paper-lab-l5-l9-registration`. Docs only; no code, no settings, no
real-money, Robinhood, queue or credential change.

## Goal

Pre-register five new lab strategy groups (operator decision 2026-11-25):
L5 short-term reversal, L6 low volatility, L7 post-earnings drift, L8
sector-neutral value, L9 the random-strategy lottery (benchmark only). Lab
cash from a separate $50,000 lab paper ledger; backtest first in phase 1,
paper from 2027-01-04 only for arms that pass the gate.

## Steps

1. Read `docs/experiments/lab_README.md`, `README.md` and `l1`-`l4` for the
   format and shared rules.
2. Check the data each group needs, before writing it down:
   - L7: `data/fmp_client.py::earnings`, `data/fmp_feeds_company.py`,
     `data/historical_store.py` (`earnings_events` notes say not PIT). Read
     one symbol's full FMP `/earnings` history (KO) to see depth and PIT
     signs; no prices or returns read.
   - L8: `data/sneqr_quality_facts.py`, `data/fundamentals_crosscheck.py`,
     `data/edgar_fundamentals.py::extract_shares`,
     `fundamentals_history` (`get_fundamentals_asof`).
3. Write `l5_short_term_reversal.md` ... `l9_random_lottery.md` with the
   template fields, a justified control per group, data sources with PIT
   handling and honest gaps.
4. L9: fix the seed and grammar, generate the 20 strategies now and list
   them in the file.
5. `lab_README.md`: append-only. Add L5-L9 index rows and one dated note:
   operator decisions, the shared `lab/control/equal_weight` arm, the
   multiple-testing guard as a PROPOSAL (Holm + beat L9's 90th percentile,
   with the 1 - 0.95^k arithmetic), and the cash check against $50,000.
6. `README.md`: one additive sentence in the lab pointer paragraph.

## Documentation update step

The deliverable is documentation: the five study files, the lab_README.md
note and index rows, the README.md pointer. CLAUDE.md/AGENTS.md unchanged.

## Verification (docs-only tier)

Mapped tests for docs/experiments and `.claude/` artifacts:
`tests/test_lab_stats.py`, `tests/test_rule_studies.py`,
`tests/test_claude_artifact_naming.py`. `tests/test_agent_docs_sync.py` not
needed (CLAUDE.md untouched).
