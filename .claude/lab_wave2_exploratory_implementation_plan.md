# Lab wave 2 exploratory additions: implementation plan

Branch `lab-wave2-exploratory`. Operator-approved 2026-12-21 after an independent design review. Four
EXPLORATORY additions to the wave-2 reads (L11, L12, L13) that decide nothing: no registered rule, arm,
metric, guard, gate or decision changes. No wave-2 read existed; none was run (synthetic tests only).

Each addition lives in the read's `exploratory_design_review` block (`bt.EXPLORATORY_REVIEW_KEY`), which
no guard, Holm family, gate, freeze check or decision reads (pinned by tests).

1. **L13 with no split cutoff.** `l7_event_inputs(..., split_cutoffs=False)` keeps a flagged name's
   events (the cutoff reads the first post-split EPS: future information; EAR reads no EPS).
   `l13_no_split_cutoff_schedules` builds top_ear / all_reporters_ear from those events;
   `l13_design_review_block` simulates them and reports raw d_t + beta/alpha from the registered
   comparison start. The registered primary keeps the cutoff ("extra report only").
   Lookahead perturbation from the raw rows (incl. a later split) + a mutation check on the cutoff path.
2. **Lottery-null diagnostics** (`wave2_lottery_diagnostics`, L11/L12/L13): the group's alpha rank among
   the registered draws with hold 63 and top 100 only (19 of 200; n used reported), from the kept
   alphas/specs; the guard's rule recomputed on gross alphas (`BookResult.gross_returns`, cheap).
   Unavailable with a reason otherwise.
3. **L13 beta**: `beta_alpha(top_ear, all_reporters_ear)` and `lab_stats.alpha_vs_control_bootstrap`.
   (Correction to the brief: L11/L12 report `beta_alpha` only; no read used the alpha bootstrap before.)
4. **L11 vs rankable names**: `lab_issuance.l11_schedules` also returns `rankable_schedule` (equal weight
   over every ranked name each quarterly signal, same fill days); low_issuance's d_t against that book,
   over the primary window (first usable year, main's ff7f412cd), from the registered 2010 start, and from
   2012-01-01 only when that is a different window (else `{"same_as": "from_comparison_start"}`).

## Cost on the 16 GB Mac

L13: one more event pass (usable events + split check) and two more books (it already builds six plus
the 200 lottery books, so about +1%). L11: one more book. Diagnostics: 201 gross OLS fits on books
already held. Alpha bootstrap: about 0.3 s at 10,000 draws on 5,300 days. The lottery books are
released (`del`) right after the guard and diagnostics.

## Docs

Dated append-only notes in `docs/experiments/l11_net_issuance.md`, `l13_announcement_return.md`,
`lab_README.md`; `docs/architecture/testing.md`; this plan and the walkthrough.

Defaults changed: none.
