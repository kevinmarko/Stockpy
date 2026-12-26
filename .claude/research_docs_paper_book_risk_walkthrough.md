# Research documents: walkthrough

**Nightly order.** `Scheduler.run_pass` calls `run_sleeve_stage()` right after the early shadows. `froze` records whether
any read froze; if so the stage runs once more (`repeat=True`) so the new read is decided the same night. The stage is
safe to repeat: eligibility, targets and universe files are write-once, marks and replay rows are insert-if-absent. An
event identical to one of the first run is not pushed twice.

**Book risk.** `compute_book_risk` reads the main account, keeps main_pipeline stock positions, and applies today's signed
weights to the last 120 finished sessions of stored returns.
- Sensitivities are fitted jointly, because HYG and SPY move together and separate betas would count the same risk twice.
  Credit is HYG minus IEF, which removes the interest-rate part of a high-yield bond fund.
- Independent bets is the squared diversification ratio: (sum of |w| x vol)^2 / portfolio variance.
- The correlation count replays each entry against the positions open at that moment and returns before that day. Entries
  are judged singly: one that would have been refused still counts as held for the next.
- Names with under 90% of the sessions are left out; below 80% of the money covered, the book figures are unavailable.
