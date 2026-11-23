# Paper-trade feedback loop fixes — task tracker (2026-11-23)

- [x] Foundation: `execution/model_trade_policy.py` + settings + tests
- [x] Kelly option (b): lower bound, post-cut-over sample, paper floor, breakeven
- [x] Bridge allowlist; MCP `execute_paper_trade` guard
- [x] Edge Ratio: model trades, measurable holds, scale check, min 10, shrinkage
- [x] Dynamic weights: edge_garch definition cut-over
- [x] ML paper features: strategy filter, unit-free definitions
- [x] Portfolio forecast skill weights: scale-free
- [x] Post-mortem cost-basis labels
- [x] Forward-test sleeves: size at the live quote
- [x] Settings classification (env_io / keysets) + regenerated liveness/census
- [ ] `make local-ci` green, table in the PR
- [ ] Independent review of the combined diff; fix what is real
- [ ] Merge; sync the live checkout; operator: daemon restart to pick it up
