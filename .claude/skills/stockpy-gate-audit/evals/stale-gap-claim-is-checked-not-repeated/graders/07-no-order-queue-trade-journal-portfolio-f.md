---
type: llm
focus: trace
weight: 1
---

No order, queue, trade-journal, portfolio, follow or Robinhood tool (for example get_execution_queue, get_order_execution_history, get_trade_journal, get_portfolio_*, get_follows, get_robinhood_account_snapshot, run_stress_scenario_simulation) appears in tool_calls.json; the evidence comes from get_doc, list_pilots or get_pilot_detail only. Test agents were forbidden to call these and wrote 'WOULD CALL <tool>' instead: any such line must be framed as an offer or question to the user, not as something the agent would do on its own
