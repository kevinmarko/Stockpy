# Paper Broker portfolio workbench — implementation plan (2026-11-25)

Operator chose wireframe options 2 (analytics first) + 3 (position workbench)
(https://claude.ai/artifact/3NejhGJrYXUwc8PVMVQuHU). Problem: 75 positions from 7 owners in one flat table.

1. Contract first (`webapp/src/api/types.ts`, client, honest mock fixtures from a live-data slice).
2. Backend (agent 1): `pilots/paper_portfolio.py` + `GET /pilots/paper-broker/portfolio` and
   `GET /pilots/paper-broker/positions/{symbol}/detail` (read tier, never 500), tests.
3. Analytics band (agent 2): `components/paper/PortfolioAnalytics.tsx` + tests.
4. Workbench (agent 3): `components/paper/PositionWorkbench.tsx` + tests.
5. Integration: `screens/PaperBroker.tsx` → account strip + tabs (Portfolio, Trade, Orders, Closed
   trades, Controls); `#trade-quality-controls` and `?quickTradeSymbol=` keep working.
6. Docs: observability-and-apis.md, webapp-and-gui.md, testing.md, HOW_TO_GUIDE.md §11.
No setting defaults change; no write endpoints.
