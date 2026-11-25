# Deferred test-infrastructure items: walkthrough (2026-11-25)

Follow-up to #1361, which left three items deferred. Each was measured before it was built; one was built and
then dropped because the measurement said it does not pay.

## Scope decisions (measured in a full `--collect-only`, `-X importtime`, capture off)
| Item | Measured | Outcome |
|---|---|---|
| Lazy `prophet` | 0.62 s cumulative per collecting process; nothing else imports it | **Done** (WP3) |
| Lazy `statsmodels` | ~0: `macro_engine.py:19` and `pairs/cointegration.py:5` import it at top level anyway | Not done |
| Lazy `pandas_ta` | 0.09 s; the daemon uses it every cycle | Not done |
| Socket / httpx guard layers | anthropic / openai / google-genai (httpx) and smtplib were unguarded | **Done** (WP1) |
| Rewrite-cache pre-warm (public CLI) | net CPU-negative on every cold run (below) | **Built, measured, dropped** (WP2) |

## WP1: socket + httpx layers (`tests/_offline_network_guard.py`)
- `socket.socket.connect` / `connect_ex` refuse an AF_INET/AF_INET6 external destination before any packet; this
  one class attribute covers `create_connection`, urllib3, ssl, smtplib, asyncio `sock_connect`, anyio and httpx.
  AF_UNIX passes.
- One `ipaddress`-based loopback rule for both layers (127/8, ::1, ::ffff:127.x, unspecified, `localhost`,
  `testserver`); the old `startswith("127.")` check let a hostname like `127.evil.example` through.
- **Trap found in exploration:** this sandbox's egress proxy listens on `127.0.0.1:43641`. Allowing all loopback
  would let every proxied external call through, so a loopback address on a configured proxy's port
  (`HTTPS_PROXY`/`HTTP_PROXY`/`ALL_PROXY`, either case, read at call time) counts as external. The old worry
  ("ProxyError becomes ConnectionRefusedError") did not apply: urllib/requests are refused a layer higher.
- httpx is not loaded at pytest startup (~0.13 s), so a `sys.meta_path` finder patches its two transports on first
  import and removes itself; `install()` stays under 2 ms.
- Sweep: the full offline suite with every new-layer refusal logged caught **no** hidden call outside the new pins.
  The value is prevention: a future test that reaches an LLM SDK or SMTP without a mock now fails fast.
- Mutation proofs: proxy check removed (3 pins fail), socket patch removed (7), httpx patch removed (3),
  everything loopback (22). With httpx unpatched the socket layer still refuses (a working backstop).

## WP3: lazy Prophet (`forecasting_engine.py`)
- `PROPHET_AVAILABLE` from `find_spec`; `_prophet_class()` returns the module global `Prophet` when bound (a
  patched fake wins) or imports and binds it under a lock; module `__getattr__` for attribute access. A
  present-but-broken install logs one WARNING, is cached (`_PROPHET_IMPORT_ERROR`, RESETTABLE) and gives the same
  NaN triple as an uninstalled one. The helper runs before `setLevel(ERROR)` because importing prophet resets its
  logger to INFO.
- `run_prophet_forecast` (h=30, h=10) and a full `generate_forecast` are bit-identical to HEAD (`float.hex`,
  seeded: prophet's intervals sample randomly). Import of `forecasting_engine`: 1.80 s -> 1.39 s cumulative (3
  runs each, shared CPU). 440 tests across the 26 prophet sites pass. Mutation proofs: eager import, local import
  shadowing the patch, fabricated stand-in, warning at DEBUG, failure not cached: each fails a pin.

## WP2: pre-warm, built and dropped
A `scripts/prewarm_pytest_cache.py` that decided warmth with pytest's exact `_read_pyc` rule and ran size-balanced
parallel `pytest --collect-only` shards, wired into `make ci` and a `local_ci` step. Fresh `git archive` copy, 691
rewrite targets, `-n 4 -k zzz_no_match_zzz` (workers collect, nothing runs):

| Run | Cold collect | Pre-warm | Warm collect after | Net wall |
|---|---|---|---|---|
| B1 | 58.1 s / 144.6 CPU-s | 27.9 s / 85.8 | 39.6 s / 75.6 | -9.4 s |
| B2 | 74.3 / 149.7 | 28.5 / 87.2 | 40.5 / 79.4 | +5.4 s (slower) |
| C | 38.6 / 147.8 | 27.4 / 88.7 | 28.4 / 73.3 | -17.3 s |

Wall times were noisy (other agents shared the CPU), but CPU is stable and net worse every time: a
`--collect-only` shard still imports every test module's dependencies (~17 CPU-s each), which costs more than the
rewrite it saves. Shipping a step that adds CPU on every cold run is not an improvement, so the script and wiring
were not committed (kept in the session scratchpad).

What would pay: rewriting without importing, through pytest's private `rewrite_asserts` / `_write_pyc_fp` in 4
processes (prototype: 5.2 s wall / 18.6 CPU-s; then a 21.0 s warm collect; about 12 s wall and 53 CPU-s saved per
fresh run). It breaks the public-CLI-only rule and pytest validates a cached pyc by mtime + size only, so a pyc
written with different rewrite settings would be trusted. Left for an explicit operator decision.

## Verification
See the PR's `make local-ci` table. Not verified: hooks under macOS bash 3.2; the `slow` and `network` suites
were not part of the WP1 sweep; native C clients, uvloop, DNS and subprocesses stay outside the guard by design.
