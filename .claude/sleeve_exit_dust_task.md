# Sleeve exit dust (task)

- [x] Root-cause the 0-share CRM sell (module_sleeves._sell_legs truncation)
- [x] Fix module legs (exact held qty) and the forward-test splitter (exact on empty, no 0 legs)
- [x] Tests: 5 new, all fail on origin/main; 472 sleeve tests pass
- [x] Known-issues doc + README row
- [ ] Quick tier gate, PR, merge
- [ ] Deploy between cycles; confirm CRM dust closed on the next cycle
