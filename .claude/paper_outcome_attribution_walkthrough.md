# Paper outcome attribution - walkthrough

## What it does
`compute_paper_outcomes()` reads the paper ledger (closed trades, open positions, entry snapshots,
validation runs) read-only and returns per-strategy stats, per-module sleeve-vs-control excess and
`main_pipeline` score attribution, and forward-test realized vs backtest. `scripts/paper_outcome_report.py`
prints it. The dynamic-weights engine now consumes each module sleeve's excess as a third, shrunk,
conservative input; the mode is still `shadow`.

## Formulas
- win_rate / expectancy_pct: over trades with a finite `realized_pnl_pct` (fractions); n >= 5.
- sharpe_proxy = mean(r)/std(r, ddof=1) * sqrt(n / span_years); n >= 10, std >= 1e-12, span >= 1 day.
- trades_per_day = (closed + open entries) / Mon-Fri ET sessions first->last trade (holidays not removed).
- Spearman IC = Pearson on average ranks; terciles = bottom/top n//3 by module points; n >= 10; constant
  score -> None.
- Dynamic weights: shrunk = excess * n/(n+30); paper_factor = 1 + 0.25*clip(shrunk/0.01, -1, 1);
  m = 0.6*m_gate_ic + 0.4*paper_factor when present, else m_gate_ic (renormalized over survivors).

## Verification
Targeted tests only (see PR). Live-DB sanity check was read-only; `main_pipeline` shows 32 closed trades,
no `module/*` sleeves yet (WS1), so module sleeve fields are None/absent as intended.

## Honest limits
- Backtest figures are strategy-level (best variant); validation history stores no win rate, so
  `backtest_win_rate` is None until it does.
- The Sharpe proxy annualizes by trade frequency over a short window; treat it as a comparison aid.
- Sleeve evidence is only as good as WS1's random control; with no control, excess is None.
