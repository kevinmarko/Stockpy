# Lab step: mark the lab book only when a sleeve has work (implementation plan)

Problem: `run_lab_sleeves` marks ~430 lab positions at live quotes every cycle, before it knows whether any sleeve has work (169-210 s idle, 2026-12-03).

Plan
1. Verified: the per-sleeve skip loop reads none of `pos_by`, `account`, `stats`, `income`. Only the quote `need` set, the start-of-day record, `cash_now` and the order loop read them.
2. Move position/account acquisition, `pos_by`, `stats` and `income` after the loop. Empty `work`: set the reason, run the shared tail (`_finish`: `ran=True`, once-only pushes, status file), return. No mark, no quote.
3. Non-empty `work`: one mark via `broker.get_account_and_positions()` (new thin `FMPPaperBroker` method over the store's one-mark read); fall back to the two reads for a broker without it. The ledger identity check stays before any mark.
4. No setting, threshold or default change; identical orders.
5. Tests in `tests/test_lab_sleeves.py` that fail on origin/main. Docs: known-issues entry + README row, fill-day duration doc line. `docs/architecture/execution.md` does not describe the step's order: no edit.
