/**
 * The mock layer's execution mode, in its own tiny module so `client.ts` can
 * report it (`apiMeta.mockMode`) without statically importing `mock.ts`,
 * which is only fetched in mock mode (see `client.ts::lazyMockApi`).
 */
export const MOCK_MODE = "review" as const; // paper-first: nothing is ever placed
