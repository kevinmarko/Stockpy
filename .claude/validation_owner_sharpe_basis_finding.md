# Validation owner: which Sharpe basis should judge the live variant? — finding

Date: 2026-11-23. Slug: `validation_owner_sharpe_basis`. Status: finding + plan for review; no code changed.

## Question

`execution/validation_owner.py::_resolve` judges the live paper-rules variant (V3X) on the **full-sample**
Sharpe/MaxDD from the family diagnostics (`variants[V].headline.full`). A standalone
`paper_rules_v3x_caps_stop_runup_validation_summary.json` instead reports the harness's **CPCV mean-OOS**
Sharpe/MaxDD (`VALIDATION_HARNESS_OOS_GATE_ENABLED=True` on this machine). For V3X these are 0.134 / 8.2% vs
0.374 / 2.0%. Which one is honest for a gate?

## Short answer

Neither number measures V3X's performance. **Do not switch the owner to the CPCV mean-OOS basis.** The
0.374 is produced by averaging over only the 17 of 45 held-out paths in which V3X traded at all and silently
dropping the other 28 (NaN Sharpe). The full-sample 0.134 is diluted by ~17.5 years in which the replay had
no regime reading and so could not trade. The honest statement is "~2.5 years of active history, Sharpe
indistinguishable from both 0 and 0.5", which the current gate renders as a FAIL (fail-closed, correct) but
with a reason string that hides why. Fix the disclosure, not the basis. Separately, the harness's NaN-path
averaging inflates 17 registry strategies' standalone numbers and needs its own decision.

## Hypothesis from the earlier session: refuted as the main cause

Hypothesis: V3X is flat most days with fat-tailed returns (kurtosis 91, skew −2.2), so full-sample
volatility is dominated by a few bad days that some CPCV paths miss.

Tails are real but they are not why the two numbers differ. The cause is the NaN-path drop.

## Evidence

All from files in `/Users/kevinlee/Stockpy-live/reports/` unless marked *rebuild*.

1. **Per-path Sharpes (actual CPCV report,** `cpcv_paper_rules_v3x_caps_stop_runup_20261123_120221.html`,
   `distribution` array, 45 paths = C(10,2)): 28 NaN, 8 × 0.7602, 8 × −0.0029, 1 × 0.2987.
   `nanmean` of the 17 finite values = 0.3739, exactly the standalone summary's Sharpe. Counting the 28 NaN
   paths as 0 instead gives 0.141, i.e. the full-sample number.
2. **Why exactly 28 / 8 / 8 / 1.** Only 2 of the 10 time blocks contain any non-zero return. Paths with
   neither block: C(8,2) = 28 (all-zero test returns → undefined Sharpe → dropped). One block only: 8 + 8.
   Both: 1. The blocks are 2022-11-29..2024-11-22 (Sharpe 1.13 in the *rebuild*) and 2024-11-25..2026-11-23
   (−0.19 in the *rebuild*); blocks 0–7 (2007–2022) are all zero.
3. **Why it is flat for 17.5 years.** Family diagnostics, V3X `regime.reading_available_pct` = 13.07%: the
   point-in-time HMM reading exists on only ~13% of days, `blocked_kill_days` = 1358; the replay fails closed
   and holds cash. First non-zero return day in the *rebuild*: 2024-06-06 (619 active days to 2026-11-23).
4. **MaxDD 2.0% vs 8.2%** is the same effect: the mean of 17 per-path drawdowns on 2-year slices vs one
   drawdown on the full series.
5. **Not specific to V3X.** All eight HMM-gated variants have 28/45 NaN paths; so do `vrp_premium_selling`
   (28), `call_credit_spread`/`put_credit_spread` (36), and the EDGAR-PIT modules (6/45) — 17 of 46 latest
   CPCV reports have NaN paths. The no-regime variants N and NONE (trade all 20 years) have 0 NaN paths and
   CPCV ≈ full-sample (0.667 vs 0.677; 0.757 vs 0.750), which is what the two bases should do when the
   strategy is actually active.
6. **Tail days (*rebuild*, active span 2024-06-06..2026-11-23, 619 days).** Ann. vol 7.2%, ann. mean 1.8%,
   Sharpe 0.255. Worst day 2025-04-04 = −4.5%. Dropping the 3 / 5 / 10 worst days lifts Sharpe to 0.83 / 1.08 /
   1.57: tails dominate *within the active span*, which is why the estimate is so uncertain, but this does not
   explain the gap between the two bases. 20-day block bootstrap of the active-span Sharpe (2000 draws):
   5/50/95% = −0.59 / 0.27 / 1.26.
7. **Rebuild vs the 11:27 report (resolved).** My rebuild gives a full-sample V3X Sharpe of 0.090, the 11:27
   family report 0.134; N and NONE are identical, the HMM-gated variants moved (V0 0.196 vs 0.102, V1 0.086 vs
   0.145, V3RX 0.297 vs 0.277). Two consecutive rebuilds are bit-identical for all 10 variants, and the rebuild
   reproduces the live `paper_rules_family_paper_rules_diagnostics.json` written at 13:47 (after the merged HMM
   default change, #1316/#1317: T = 64, floor 0.03) to 4 decimals for all 10 variants. So the 0.134 → 0.090
   shift is the HMM-default change, not data drift or non-determinism, and the rebuild numbers in items 2 and 6
   are the live ones. Items 1 and 4 (the CPCV NaN-path arithmetic and the 0.374 / 2.0% standalone numbers) come
   from the pre-change 12:02 run; the mechanism does not depend on the HMM defaults (the reading exists on ~13%
   of days either way), but the standalone entry should be re-run to quote post-change CPCV numbers. A thin
   619-day history moved by ~0.04 Sharpe when the HMM defaults moved: the sensitivity itself matters.

## Decision

| Basis | Verdict | Why |
|---|---|---|
| Full-sample (today) | **Keep as the pass/fail basis** | Fails closed; doesn't reward non-trading. Understates, but so does zero evidence for 17.5 years deserve credit. |
| CPCV mean-OOS (nanmean) | **Reject** | Conditions on the paths where the strategy traded; averages 2 blocks' worth of data; raises Sharpe 0.134→0.374 purely by dropping NaN. Violates the "graduated degrade" rule in reverse (a missing component is excluded *and not disclosed*). |
| Active-span Sharpe | **Disclose, don't gate** | The only number about actual V3X trading, but 619 days / 2.5 y with a CI spanning 0 to >1; promoting it to a gate would be a threshold change by another name. |

DSR stays deflated for the 15 family trials (`selection_and_dsr.per_variant[V3X].dsr_family_trials` = 0.132);
neither basis touches it. No thresholds change; `RISK_GATE_VALIDATION_OWNER_ENABLED` stays off.

What the verdict is really missing is **why**: "Sharpe=0.134 <= 0.5" reads as "V3X performs badly". The truthful
reading is "V3X has 619 active days; its Sharpe there is 0.09–0.26 with a CI of roughly −0.6..1.3; not enough
evidence either way, and the replay cannot yet model the live earnings blackout or probe sizing".

## Follow-ups outside this change

* Harness: `run_cpcv_evaluation` `_nanmean_or` drops NaN paths without reporting how many (summary JSON has no
  `n_oos_paths_valid`). Affects 17 strategies' standalone Sharpe/MaxDD/`deployable`. Needs an operator
  decision on a fail-closed rule (valid-path fraction minimum) — see plan Phase B.
* Why the PIT HMM reading is available on only 13% of days (macro store history?). If the macro history can be
  extended, the replay gains years of real evidence and the whole question changes.
