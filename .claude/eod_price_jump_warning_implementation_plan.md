# Bar store: warn when adjusted and as-traded prices disagree (implementation plan)

Status: **approved by the operator on 2026-12-26 with the recommended answers in section 8, and built the same day.**
What differs from this plan: `.claude/eod_price_jump_warning_walkthrough.md`.
Tier: "Everything else" (`data/eod_bar_store.py`, `validation/lab_books.py`): plan, branch, PR, quick gate.
This extends the existing store. It adds no data source and makes no FMP request.

## 1. Problem

FMP's `dividend-adjusted` history has false one-day jumps around some spin-offs, mergers and special payouts.
Example: FIS on 2008-07-03 shows +421% adjusted, while the as-traded price went from $20.36 to $20.14.
The lab computes every return from the adjusted series, and nothing flags such a day today.

Measured on 2026-12-22 (read-only side check, frozen reads untouched): replacing the bad days' returns with
SPY's changes no Holm or lottery verdict for L1, L3, L5, L6, L7, L11, L12 or L13. The largest single distortion
was a false +5.44 points in one day for L5 (IVZ, 2007-10-01). So this is a guard for the future, not a repair of
past results.

## 2. What it does, and what it does not

- After a store job, it compares each updated symbol's two stored series and **logs** days that disagree.
- It **pushes one alert per job** for new, liquid cases.
- It **never** changes a price, a return, a manifest, a target or an order.

## 3. The rule

For consecutive stored bars, `la` and `lw` are the log returns of the adjusted and as-traded closes. A day is
flagged when all of these hold:

1. The adjusted move is larger than 10%: `|la| > ln 1.10`.
2. The series disagree by more than 5%, plus the error cent rounding can cause: `|la - lw| > ln 1.05 + rounding`.
   Adjusted prices are rounded to the cent, so a $0.30 adjusted price can be off by almost 2% on its own.
3. No ordinary split explains it: `exp(la - lw)` is not within 2% of a common split ratio (1.5, 2, 2.5, 3, 4, 5,
   6, 7, 8, 10, 12, 15, 20, 25, 30, 50, or its inverse).

It is **alert-worthy** when it is also liquid: the previous as-traded close is at least $5 and the trailing 60-session
median dollar volume, through the day before, is at least $20M. Other cases are logged only.

A missing, zero or non-finite input means "not measured" for that day. It is never counted as clean.

### Replay on the stored history (2004 to 2026-12-21, read-only, without the rounding term)

| Rule | All symbols | Liquid only |
|---|---|---|
| Mismatch (this rule) | 325 days, 120 symbols | **35 days, 30 symbols: about 1.5 a year** |
| Rejected: "spike that reverses in 5 days" | 728 days | 4 days, all real 2008 and 2020 market moves |

- **Caught:** FIS (2006, 2008), MDLZ, EXPE, BKR, DHR, TT, HR.
- **Correctly quiet:** HIG 2008-12-05, MRNA 2026-08-19, TSLA's 2020 split.
- **Missed, known limits:**
  - WBD 2008-09-18 and AMC 2022-08-22: the disagreement is almost exactly 2:1, so it looks like a split.
  - IVZ and IDXX 2007: the bad print is in **both** series, so they agree with each other. The reversal rule
    that could catch these was mostly noise, so it is left out.
  - SPGI 2026-07-01 and CTVA 2026-10-01: moves under 10%.
- Not all 35 were checked one by one. Some may be real moves with a bad as-traded print, so the text says "check",
  not "wrong".

## 4. Changes

1. **New `data/eod_jump_check.py`** (pure functions, no I/O, same pattern as `data/eod_rescale_shadow.py`):
   `find_mismatches(adj, raw, volume)`, vectorized, plus the constants above with comments. They are not settings.
2. **`data/eod_bar_store.py`**
   - New table `eod_jump_log`, keyed by `(symbol, date)`: both returns, liquidity, `first_seen_utc`, `job`,
     `alerted`, `resolved_utc`. The table is created on first open; no existing table changes.
   - `_ensure_outcomes` runs the check once at the end of a job, only for symbols that job updated and that hold
     both variants. A top-up checks the last 30 sessions. A cold fetch or full refetch checks the whole history,
     because FMP can apply a wrong factor days later to every older bar.
   - A flagged day that stops being flagged after a refetch gets `resolved_utc`. Rows are never deleted.
   - Any failure is one logged warning. The job, its manifest and the lab pass carry on (CONSTRAINT #6).
3. **Alert**: the existing `_alert` helper, one message per job with at most 10 names, then "+N more". Each case
   alerts once.
   - **First run:** the existing history is recorded as a baseline with one log line and no alert.
   - **Newly added symbols:** old cases are recorded silently; cases in the last 30 sessions do alert.
4. **CLI**: `python -m data.eod_bar_store jump-report [--since D] [--all] [--json]`. It opens the database
   read-only (`status` does not, so this must not copy it).
5. **Lab sleeves, wording only** (`scripts/lab_sleeve_build.py`): when a new target holds a name with an open
   liquid case in the last 275 sessions, the existing "targets written" event adds "check prices: SYM (date)".
   Weights and names do not change.
6. **False overflow warnings** (`validation/lab_books.py:610`): keep `w @ r`, silence the matmul flags around that
   line only, and raise if the result is not finite.
   - Why not switch to `(w * r).sum()`: that can change the last digit of a result. Keeping `@` means frozen
     reads can still be reproduced bit for bit, as today's check relied on.
   - Why this is safer than today: a genuine overflow would stop the read instead of adding one more ignored
     warning.
   - `validation/lab_etf_trend.py:248` uses `@` on ten ETFs. No warning was seen there, so it stays as is.

## 5. Tests

- `tests/test_eod_jump_check.py`: a spin-off is flagged; 2:1, 3:2 and reverse splits, ordinary dividends and real
  crashes are not; penny rounding is not; NaN, zero and gaps are "not measured"; the $5 and $20M edges; future bars
  never change an earlier day's flag (perturbation test).
- `tests/test_eod_bar_store_jump_log.py` (tmp DB, `tests/_eod_bar_store_fakes.py`): baseline is silent; one alert
  per case; resolved after a refetch; a failing check leaves the manifest and `manifest_sha` identical; no extra FMP
  request; the report works on a read-only file.
- `tests/test_lab_books*.py`: benign wide inputs give no warning and the same bits as before; a non-finite result
  raises.
- Sleeve wording: target weights are identical with and without an open case.

## 6. Documentation

- `docs/FMP_INTEGRATION.md`: new section (rule, limits, table).
- `docs/architecture/data-layer.md` and `docs/architecture/testing.md`: new module and tests.
- `docs/RUNBOOK.md`: what to do when the alert arrives.
- `docs/known_issues/eod_adjusted_price_jumps_2026_12.md` plus its README row: the stock list, the measured impact
  and the Accelerate false alarms.
- `docs/experiments/lab_README.md`: a dated note with the side check's results; no rule changes.
- `CLAUDE.md` / `AGENTS.md`: no change.

## 7. Verification and rollout

1. The targeted tests above plus `make local-ci ARGS="--profile quick"`.
2. Before merge, replay the final code on the Mac's store read-only. Expect about 35 liquid cases or slightly fewer
   (the rounding term can only remove cases), including the eight in "Caught".
3. Merge. The nightly lab pass picks it up from the live checkout. A daemon restart needs the operator's OK.
4. After the first pass: baseline recorded, no alert, and the added time (target: under 30 seconds).

Rollback: revert the PR. The extra table is harmless if left.

## 8. Decisions for the operator

1. **Alert threshold.** Recommended: 10% and $20M a day, about 1.5 alerts a year. A 6% threshold would catch
   cases like SPGI and CTVA but adds more noise.
2. **What the alert leads to.** Recommended: warn only. Automatically skipping a flagged stock would change
   pre-registered lab rules, so it would need a dated amendment.
3. **Correcting the known bad days.** Recommended: no. The verdicts don't change, and hand-edited prices would break
   the store's "only FMP answers are stored" rule.
