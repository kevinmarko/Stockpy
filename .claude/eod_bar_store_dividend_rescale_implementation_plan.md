# Implementation plan: rescale stored dividend-adjusted bars locally instead of re-downloading them

Status: **phases 1–2 approved by the operator (2026-12-18)**; phase 1 built (`data/eod_rescale_shadow.py`, FMP_INTEGRATION §29). Phase 3 needs a second OK after the phase-2 report. Tier: "Everything else" (data layer:
`data/eod_bar_store.py`), so it goes plan → branch → PR, with the quick gate.

## 1. The problem, measured

These numbers come from read-only queries on the operator's Mac: the FMP byte ledger
`~/.stockpy_local/fmp_usage/ledger.db` and the bar store's `eod_mismatch_log` in
`~/.stockpy_local/fmp_eod_bars.db`, 2026-12-08 to 12-18.

**What the nightly bar pass costs.** The 02:30 lab-scheduler pass costs about **22 MB a night (~470 MB a month,
~1.2% of the 40 GB plan)**. It is made of two parts:
- **Incremental top-ups are already cheap.** About 1,300 symbols × 2 variants × ~1.1 KB ≈ **3 MB a night**.
- **About 85–90% is full-history re-downloads.** Each one fetches 2004→today, about 290 KB on average.
  - 12-15: 175 of these cost 50 MB.
  - 12-17: 238 cost 19 MB.
  - 12-18: 40 cost 10 MB.

**Why they happen.** Almost all of them are `top_up` / `every_bar` mismatches on the `dividend-adjusted` variant.
That is the signature of an ex-dividend rescale:
- When a company goes ex-dividend, FMP multiplies every earlier adjusted price by one factor (about
  1 − dividend/price).
- So every stored bar in the 5-session overlap differs from FMP's new answer.
- The store compares exactly (`EXACT_REL_TOL = 1e-12`). Rule 2 therefore re-downloads the whole history, so the
  stored series never mixes two price scales.
- Volume per night: 4–18; Monday 12-15 had 61 (Friday and Monday ex-dates). The names include WMT, ADP, PSA,
  META, BCE, KO-style payers.

**Today's behaviour is correct.** This plan is only about getting the same bytes onto disk without downloading
them.

## 2. What the data shows about FMP's adjusted series (read-only, 12-18)

- **FMP's dividend-adjusted closes are rounded to the cent.** In a sample of 6 dividend payers from 2010 on,
  25,000 closes had at most 2 decimals; none had more.
- **adjusted ÷ raw is piecewise constant.** "raw" here is the stored `non-split-adjusted` close. The ratio changes
  only at ex-dates (and splits). It wobbles only in the 5th decimal, which is the cent rounding.
  - Example, KO: about 0.98225 through 2026-06-12, then about 0.98857 from 06-15 (its ex-date).
  - The step is 0.99357, which is close to 1 − 0.52/81.

**Working model:** `adjusted_t = round(raw_t × F_t, 2)`, where `F_t` is a cumulative factor. `F_t` is the same for
every bar between two corporate actions. A new dividend multiplies `F_t` by one constant `r` for every bar
before its ex-date.

If the model is exact, a rescale can be reproduced locally **to the cent**. The weekly exact audit then stays
exact, with no loosening of the integrity check. If the model is only approximate (FMP rounds differently, uses
another factor convention, or revises other history at the same time), a local rescale would fail the next
audit. That would cost the same download plus a window of slightly wrong history.

**So step one is to measure, not to change.**

## 3. Phases

### Phase 1: shadow measurement, no behaviour change, no extra FMP bytes

**Where.** In `EodBarStore._top_up`, at the point where a `dividend-adjusted` symbol hits a mismatch that leads to
`_full_refetch(..., "top_up")`.

**What it does:**
1. Before the refetch, read the stored history of that symbol-variant, and of the same symbol's
   `non-split-adjusted` variant, into memory. This is a local read.
2. Let the full refetch run exactly as today.
3. Afterwards, compare the refetched history with each estimator's prediction, and write one row per estimator to
   a new table `eod_rescale_shadow`. Columns:
   - `ts_utc, job, symbol, estimator, n_bars, n_exact_close, n_exact_ohlc, max_abs_cents, r_estimate,`
   - `first_diff_date, overlap_exact (0/1)`.
4. Any exception in the shadow code is caught and logged. It must never fail or slow the real refetch beyond the
   local reads (CONSTRAINT #6).

**Estimators, all computed from data already on disk or in the refetch overlap:**
- **E1, rescale the rounded adjusted:** `new = round(old_adj × r̂, 2)`. `r̂` is the median of fetched ÷ stored
  closes over the overlap bars that precede the newest new bar.
- **E2, segment-factor model:**
  1. Fit `F_seg` per segment between jumps in adj/raw, as the median over the segment's bars.
  2. Compute `new = round(raw × F_seg × r̂, 2)`.
  3. Bars on or after the detected ex-date keep the fetched value.
- **E3** (only if E1 and E2 both miss): E2 with `r = 1 − D / raw_close(ex−1)`, using the dividend amount. That
  needs `/dividends` rows we may already have elsewhere (the daemon's dividend feed). If it would cost a new FMP
  call, E3 is dropped rather than added.

**Tests:**
- `tests/test_eod_bar_store_rescale_shadow.py`, using synthetic frames built with the working model. Each
  estimator must reproduce the model exactly. Each must report a miss when the model is broken by off-by-a-cent
  rounding, a split inside the window, or a scattered revision.
- The shadow path must be proven not to change the stored rows, the coverage record or the bytes fetched
  (byte-for-byte equal to a run without it).
- The test DB isolation fixtures already cover the store.

**Docs:** `docs/FMP_INTEGRATION.md` gets a new section ("Dividend rescales: shadow measurement"), plus one line in
§14. `docs/architecture/data-layer.md` (the eod_bar_store entry) and the `docs/architecture/testing.md` index
are updated.

**Cost:** zero new FMP bytes. Some extra CPU and memory per rescale event: one symbol's history, ≤ 6,000 rows.

### Phase 2: decision, after about 3 weeks (≥ 150 events, including at least one quarterly ex-date cluster)

A read-only report (`python -m data.eod_bar_store rescale-shadow-report`) shows, per estimator:
- the share of events reproduced **exactly to the cent for the whole history**, Close and OHLC;
- the miss patterns.

Decision rule, written down now so it can't drift:
- **Go to phase 3** only if one estimator reproduces **≥ 99.5% of events exactly**, with every miss caught by its
  own overlap check (no miss that the overlap would have passed).
- **Otherwise stop.** Phase 1's shadow code is removed (or left logging, if the operator prefers), and the
  finding is recorded in `docs/FMP_INTEGRATION.md`. "FMP's rescales cannot be reproduced locally" is an honest
  outcome, and full refetch stays.

### Phase 3: use the local rescale (only if phase 2 passes)

On a `dividend-adjusted` `every_bar` top-up mismatch, apply the winning estimator, then gate the result:
1. **Per-event proof.** The prediction must equal FMP's fetched overlap bars exactly (all price columns,
   `EXACT_REL_TOL`).
   - The overlap is 5 sessions; it can be widened to 10 at about 0.5 KB more per event.
   - If any overlap bar differs, fall back to today's full refetch.
2. **Guard rails.** Any of these means a full refetch, as today:
   - no stored `non-split-adjusted` history for the same dates (E2/E3);
   - a split inside the window (the raw-ratio jump is far from 1);
   - a `scattered` pattern.
3. **Write path.** The local rescale writes the whole symbol-variant in one transaction, like `_full_refetch`.
   - It records a new `adjustment_epoch`, so manifests and frozen reads see the history changed (manifest epochs:
     `eod_bar_store.py` around line 1465).
   - It logs `action = "local_rescale"` in `eod_mismatch_log`.
4. **Safety net.**
   - The existing weekly random 20-bar audit keeps comparing exactly. A wrong local rescale is caught within a
     week and triggers a full refetch.
   - In addition, the first local rescale of each symbol is followed by an audit window on the next pass.
5. **Setting.** `EOD_BAR_STORE_LOCAL_RESCALE_ENABLED`, default **on** per the default-value policy. It is not a
   real-money key. Turning it off restores today's behaviour exactly.

**Tests:**
- exact reproduction on model frames;
- fallback on every guard;
- the epoch changes;
- an audit after a deliberately wrong rescale triggers a full refetch;
- no yfinance and no extra fetch.

**Docs:**
- `docs/FMP_INTEGRATION.md` (rule 2 now has a local-rescale branch) and §14;
- `docs/architecture/data-layer.md`;
- the RUNBOOK §3.35 mismatch-review note;
- CLAUDE.md only if a rule changes. It shouldn't: the "FMP daily-bar history goes only through
  `data/eod_bar_store.py`" rule is unchanged.

## 4. Expected saving

- **If phase 3 ships:** about 18–20 MB a night saved, roughly **400 MB a month, about 1% of the plan**. Nightly
  bar cost drops from ~22 MB to ~3–5 MB.
- **If phase 2 fails:** nothing is saved, and phase 1 cost only local CPU.

## 5. Risks and what bounds them

- **Wrong history from a bad local rescale.** Bounded by three things:
  - the per-event exact overlap proof;
  - the guard rails;
  - the weekly exact audit, plus the post-rescale audit.
- **Lookahead.** None. Rescaling past prices by a later dividend is what "dividend-adjusted" already means. The
  store's convention and every reader are unchanged. The perturbation tests on lab readers still apply.
- **Hiding a real FMP history revision.** Only `every_bar` rescales whose overlap matches exactly take the local
  path. `scattered` mismatches (real mid-history corrections) keep the full refetch.
- **The concurrent lead session.** The new lead session owns live operations. This plan touches only the bar store
  code and docs. Phase 1 changes nothing live until it is merged and the nightly job runs it. No daemon restart is
  needed, because the store runs in the lab-scheduler and job processes. `daemon_read` paths only read; check this
  in the PR.

## 6. Side finding (not in scope, flagged for a separate decision)

Because FMP rounds adjusted prices to the cent, old, heavily adjusted, low-priced bars carry rounding noise.
- **Example:** a 2004 close adjusted down to $3.17 has ±0.16% rounding error per bar, which feeds directly into
  daily returns in long backtests.
- **A possible remedy:** compute returns from raw × our own factor in place of FMP's rounded adjusted series.
- This is a validation-fidelity question for the strategy-validation owners, not part of this plan.

## 7. Checklist

- [x] Operator approves phases 1–2 (2026-12-18; phase 3 needs a second OK after the phase-2 report)
- [x] Phase 1 branch `eod-rescale-shadow`: code + tests + docs; targeted tests + `make local-ci ARGS="--profile quick"`
- [ ] PR with the gate table; merge; pull on the Mac (no daemon restart; confirm no daemon import changes)
- [ ] Phase 2 report after ≥ 150 events; operator decision
- [ ] Phase 3 (if approved): branch, tests, docs, PR

## 8. Phase-1 build notes (2026-12-18)

- **Added `E2_oracle_r`.** It is a diagnostic only: E2 with `r` fitted on the real refetch. It separates "the
  model is wrong" from "`r` cannot be estimated from a few rounded overlap bars".
- **E3 (the dividend amount) is not built.** Getting dividend amounts would add an FMP call to an admitted job,
  and §3 said to drop E3 in that case.
- **Synthetic, model-exact data already shows the limit.** E1 and E2 miss by a cent on many bars. The oracle
  misses on a few, because cent rounding leaves each old segment's factor uncertain. So an exact local rescale
  probably needs the exact dividend amounts: about 20 KB per symbol for a full `/dividends` history, against
  about 290 KB per bar refetch, so still around 90% fewer bytes per event.
- **What the live shadow will tell us.** Whether FMP follows the model at all. If live oracle exact-shares look
  like the synthetic ones, the model holds, and a separately planned E3 / `/dividends` path is the candidate for
  phase 3.
