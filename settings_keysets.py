"""Committed key-set constants for the runtime settings store.

This module answers two narrow questions about ``settings.Settings`` fields:

``BOOTSTRAP_KEYS``
    Which fields must NEVER be sourced from the runtime settings store — not
    "needs a restart to take effect", but "even *storing* the override is
    wrong".

``DANGEROUS_KEYS``
    Which fields, when written through *any* settings editor, should require an
    explicit operator confirmation step rather than applying like an ordinary
    tunable.

The two are ORTHOGONAL classifications. A field can be bootstrap-only without
being dangerous, dangerous without being bootstrap-only, or (today) neither.
They are currently disjoint — see ``tests/test_settings_keysets.py``, which
asserts that and every other structural property claimed here.

--------------------------------------------------------------------------
Why this module is a dependency-free leaf
--------------------------------------------------------------------------
A later change will add ``runtime_flags.py`` — a stdlib-only leaf at the repo
root, imported BY ``settings.py``, that loads the runtime store from a JSON
file. Because ``settings.py`` imports it, it can never import ``settings``
back. ``runtime_flags.py`` will import ``BOOTSTRAP_KEYS`` from here, so THIS
module inherits the same constraint:

    **Never import ``settings``, ``shared.env_io``, or anything non-stdlib at
    module scope here.** The names below are deliberately plain string
    literals, not derived from ``Settings.model_fields``. The test module does
    the cross-checking; this module stays importable from anywhere, including
    from inside ``settings.py``'s own import.

That is also why every claim below is stated as a comment plus a machine-
readable reason string, rather than computed: a computed set would need the
very imports this file cannot have.

--------------------------------------------------------------------------
Relationship to the OTHER key sets already in this repo
--------------------------------------------------------------------------
These constants ADD to, and do not replace or override, the existing
classifications. Nothing here changes any current runtime behavior.

``shared/env_io.py::SECRET_KEYS``
    Credentials. Masked on read, ``SecretWriteError`` on write, never
    GUI-writable at all. A strictly stricter mechanism than anything here.

``shared/env_io.py::ALLOWED_KEYS``
    The ``.env``-writer allowlist. Membership means "a GUI/API editor may
    persist this to ``.env``", which is a DIFFERENT mechanism from the runtime
    store: a ``.env`` write is durable and takes effect at next launch, and is
    unaffected by ``BOOTSTRAP_KEYS``.

``shared/env_io.py::EXCLUDED_FROM_GUI``
    The third bucket: 8 filesystem paths. Used to also hold 12 fail-closed
    write/execution gates, hand-set in ``.env`` only; those were reclassified
    into ``ALLOWED_KEYS`` on 2026-08-08 by explicit operator decision (see
    that module's own comment) and now carry no marker here at all — see
    ``HAND_SET_ONLY_KEYS`` below for where they live now.

``api/pilots_api.py``'s scoped editors
    ``_TUNABLE_INDEX`` / ``_SENTIMENT_INDEX`` / ``_SECTOR_SELECTION_INDEX`` /
    ``_FMP_INDEX``, each already shipped with its own ``GET``/``PUT`` pair and
    write-permission gate. (An ``_ETF_TRANSMISSION_INDEX`` editor existed until
    the ETF feature was archived in 2026-09.)

``docs/settings_liveness.json``
    Per-field ``live_safe`` / ``restart_required`` / ``no_op``. Necessary
    context for ``BOOTSTRAP_KEYS`` but NOT sufficient: ``restart_required`` is
    an ordinary, expected outcome for ~78 fields (captured in some
    constructor, read once at module scope, …) and the hot-reload UI is meant
    to surface that honestly. ``BOOTSTRAP_KEYS`` is the much smaller set where
    the store should refuse to hold a value at all.
"""

from __future__ import annotations


# ==========================================================================
# BOOTSTRAP_KEYS
# ==========================================================================
# Structural exclusions from the runtime settings store.
#
# The bar each entry has to clear: a stored override would leave the process
# in a state that is WORSE than not having applied the change — self-
# inconsistent, self-referential, or split across two incompatible resources —
# rather than merely "the old value is still in force until you restart".
#
# Deliberately EXCLUDED, with evidence, so a later pass does not re-add them:
#
#   * ``LOG_LEVEL`` — "logging configuration read before anything else
#     initializes" is a real bootstrap category in general, but it has ZERO
#     qualifying fields in THIS tree. Every module-scope
#     ``logging.basicConfig()`` call in production code hardcodes
#     ``logging.INFO``. The one reader of ``settings.LOG_LEVEL`` is
#     ``alerting.setup_logging()``, which reads it once, when it first
#     configures the root logger, and returns early on every later call (the
#     old ``gui/app.py`` reader was deleted with ``gui/``). A stored override
#     therefore takes effect at the next process start, never mid-run — late,
#     not unsafe. Storing ``LOG_LEVEL`` is harmless; applying it to an
#     already-configured root logger needs a restart, which is the ordinary
#     ``restart_required`` outcome. Corroborating evidence: it is already
#     exposed by the shipped ``_TUNABLE_INDEX`` editor, and that editor is not
#     broken.
#
#   * The other 6 ``EXCLUDED_FROM_GUI`` filesystem paths
#     (``PROMPT_CACHE_DIR``, ``WATCH_RULES_FILE``, ``ALERT_FILE_PATH``,
#     ``GRAVITY_AI_RUNNER_OUTPUT_PATH``, ``LLM_COMMENTARY_CACHE_PATH``,
#     ``SYNC_WATCHLIST_FILES``) — these are consumer paths. None of them can
#     participate in resolving the store's OWN location, so none is
#     self-referential the way ``OUTPUT_DIR`` is.
#
# Every entry below is ``restart_required`` in ``docs/settings_liveness.json``
# EXCEPT the two ports, which that classifier reports ``live_safe``. That
# disagreement is real, understood, and asserted explicitly in the test module
# rather than suppressed — see ``ORCHESTRATOR_API_PORT``'s reason below and
# ``tests/test_settings_keysets.py::TestLivenessCrossReference``.

BOOTSTRAP_KEY_REASONS: dict[str, str] = {
    # ---- self-referential: the store's own file location -------------------
    "OUTPUT_DIR": (
        "Self-referential. Every JSON state file this platform writes lives "
        "under OUTPUT_DIR (state_snapshot.json, daemon.json, "
        "execution_queue.json, scan_candidates.json), so the runtime store's "
        "own file path resolves through it. A store that could relocate "
        "itself would decide where to look for the value that decides where "
        "to look. Also captured at module scope in six separate consumers "
        "(execution/kill_switch.py:43 among them), so a live change is "
        "half-applied on top of being circular."
    ),
    "LOCAL_DATA_ROOT": (
        "Self-referential one level deeper than OUTPUT_DIR. OUTPUT_DIR "
        "itself now derives its default from LOCAL_DATA_ROOT (settings.py's "
        "_derive_local_data_root_paths model_validator, since OUTPUT_DIR is "
        "None unless explicitly overridden), so a runtime-store change to "
        "LOCAL_DATA_ROOT would move the ground OUTPUT_DIR's own resolution "
        "stands on, not merely the value of a sibling field. It is also the "
        "machine-global root every worktree/checkout on this machine shares "
        "for models, SQLite DBs, and caches (see settings.py's field "
        "docstring) -- a live relocation mid-process would split every "
        "already-constructed store/model-loader (pointed at the old root) "
        "from every one constructed afterward (pointed at the new one), on "
        "top of the OUTPUT_DIR circularity above."
    ),

    # ---- database connection: split-brain, not staleness -------------------
    "DATABASE_URL": (
        "A live change is data-corruption-shaped, not restart-shaped. "
        "db_config.create_db_engine() reads it once per engine construction, "
        "and every store (transactions_store, historical_store, "
        "run_history_store, cap_audit_store, sector_correlation_store, "
        "iv_engine) builds its engine in its own __init__ at a different "
        "moment. Overriding it mid-process means stores constructed before "
        "the change keep writing to database A while stores constructed "
        "after write to database B, in one process, with no error. SECRET "
        "too (may embed credentials), but that is a separate mechanism."
    ),
    "MCP_DATABASE_URL_RO": (
        "Same split-brain as DATABASE_URL, on the read-only seam. It also "
        "selects WHICH read-only enforcement applies: a restricted Postgres "
        "ROLE (a hard boundary) when set, versus the defeasible "
        "postgresql_readonly=True session GUC when unset (db_config.py's "
        "module docstring). Toggling that distinction live means two "
        "concurrently-live read-only engines in one process disagree about "
        "whether their read-only guarantee is enforceable."
    ),
    "PAPER_LAB_DATABASE_URL": (
        "Same split-brain as DATABASE_URL, for the separate paper-lab ledger "
        "(execution/paper_lab_ledger.py). Lab stores and brokers are opened at "
        "different moments (daemon start, each lab step, each API read); a live "
        "change would leave some writing lab fills to database A and others to "
        "B, splitting one ledger's cash across two files with no error. SECRET "
        "too (a DSN may embed credentials)."
    ),
    "PAPER_SLEEVES_DATABASE_URL": (
        "Same split-brain as PAPER_LAB_DATABASE_URL, for the separate paper-sleeves "
        "ledger (execution/paper_sleeves_ledger.py, 2026-12-01). Sleeves stores and "
        "brokers are opened at different moments; a live change would split one "
        "ledger's cash across two files with no error. SECRET too (a DSN may embed "
        "credentials)."
    ),
    "PAPER_AGENT_DATABASE_URL": (
        "Same split-brain as PAPER_LAB_DATABASE_URL, for the agent paper test's ledger "
        "(execution/paper_agent_ledger.py). A live change would split its cash and "
        "positions across two files with no error. SECRET too (a DSN may embed "
        "credentials)."
    ),
    "PAPER_SLEEVES_LEDGER_SWITCH_DATE": (
        "Decides which paper ledger a sleeve ENTRY may trade on, per ET session "
        "(execution/paper_sleeves_ledger.py). A live change in the middle of a "
        "session would route some of that session's sleeve orders to the main "
        "account and the rest to the sleeves ledger, so one sleeve's same-day "
        "orders, traded-today checks and idempotency keys would span two "
        "databases. Set in .env and restart the daemon before the date."
    ),
    "DB_POOL_SIZE": (
        "Consumed at the same one-shot site as DATABASE_URL "
        "(db_config.create_db_engine / create_readonly_db_engine, Postgres "
        "branch only). Honest scoping: its failure mode is milder than the "
        "URL's — inconsistent pool sizing across engines, not split-brain "
        "data — but it is read by the same builder at the same moment, so "
        "splitting it from the URL would let an operator half-reconfigure "
        "one connection pool. Grouped for coherence, not equal severity."
    ),
    "DB_MAX_OVERFLOW": (
        "Identical reasoning to DB_POOL_SIZE — the second of the two "
        "Postgres pool-sizing arguments read by db_config's engine builders."
    ),

    # ---- ports: bound once, but read live by clients -----------------------
    "ORCHESTRATOR_API_PORT": (
        "Bound once, read live — the worst combination. "
        "desktop/orchestrator_daemon.py passes it to uvicorn.Config at "
        "daemon startup (lines 254, 340, 421) and the socket stays on that "
        "port for the life of the process; it is also stamped into "
        "output/daemon.json at startup. But shared/daemon_client._base_url() "
        "re-reads it on EVERY call (its docstring says so explicitly), and "
        "api/pilots_api.py imports that client for get_status / trigger_run "
        "/ set_interval, plus reports the port in its own status payload "
        "(line 2887). A stored override therefore does not go stale — it "
        "actively splits the process: the server listening on the old port, "
        "the client dialling the new one, and the status surface reporting a "
        "port nothing is bound to. Note docs/settings_liveness.json says "
        "live_safe; that is a correct answer to a narrower question (the "
        "read is fresh) and is exactly why the socket bind has to be "
        "reasoned about here instead."
    ),
    "PILOTS_API_PORT": (
        "Same one-shot uvicorn.Config bind as ORCHESTRATOR_API_PORT "
        "(desktop/orchestrator_daemon.py:280) and likewise echoed into "
        "output/daemon.json as pilots_api_port at startup. Included as the "
        "matching half of the pair so the two ports cannot drift apart in "
        "how they are treated. Also classified live_safe by the liveness "
        "classifier, for the same narrower-question reason."
    ),
}

BOOTSTRAP_KEYS: frozenset[str] = frozenset(BOOTSTRAP_KEY_REASONS)


# ==========================================================================
# DANGEROUS_KEYS
# ==========================================================================
# Fields whose write should require explicit operator confirmation ("type the
# field name to confirm"), even when the write is well-formed and applies
# successfully. This is a SAFETY classification about the consequence of the
# new value, not about whether the change can take effect.
#
# Evaluated against ANY field, not only fields some editor currently exposes —
# a future editor may add one, and the classification should already be there
# when it does.
#
# Two sources, kept as separate named constants so drift in either is
# attributable.

# -- Source (a): the platform's own "never GUI-writable" markers -------------
#
# Fields carrying an explicit "Never GUI-writable" / "hand-set in .env only"
# marker in settings.py, cross-checked by scripts/measure_settings_census.py
# against whether that claim currently holds.
#
# EMPTY as of 2026-08-08. Until then this held the 11 fail-closed write/
# execution gates (12 counting CACHE_LONG_SHORT_WRITES_ENABLED, added and
# already contradicting this set in the introducing PR — see the drift note
# below) that were EXCLUDED_FROM_GUI. Per explicit operator decision (PR #630
# audit) all 12 were reclassified into ALLOWED_KEYS (then in gui/env_io.py, now
# shared/env_io.py): "not
# secret information" is now the sole bar for GUI-writability, replacing the
# older "a GUI bug must never flip this on" theory this set encoded. Rather
# than simply deleting the safety signal those markers carried, all 12 were
# moved into SAFETY_CRITICAL_KEY_REASONS below instead of being dropped
# outright — they remain DANGEROUS_KEYS members (typed confirmation required
# on write, on any editor that exposes them) even though they are no longer
# hand-set-only. This set is intentionally left in place, empty, rather than
# deleted: a future genuinely-hand-set-only marker in settings.py should still
# land here, and the drift test below still enforces that.
#
# NOT included, and deliberately not second-guessed: BROKERAGE_CONNECT_ENABLED,
# UNIVERSE_SYNC_ENABLED and AGENTIC_DISCOVERY_ENABLED were moved OUT of this
# hand-set-only category and INTO ALLOWED_KEYS on 2026-08-02 by explicit
# operator decision (CLAUDE.md's env-write-safety bullet), each still
# independently gated by its own endpoint's command token — the same pattern
# the 2026-08-08 decision above generalized to the remaining 12.
#
# DRIFT: tests/test_settings_keysets.py reads
# docs/settings_field_census.json's hand_set_markers.marked_fields and asserts
# this set equals the non-secret, comment_claim_holds=True subset EXACTLY. Add
# a new hand-set-only field to settings.py without adding it here and that
# test fails loudly.
HAND_SET_ONLY_KEYS: frozenset[str] = frozenset()

# -- Source (b): safety-critical fields, marker or no marker ----------------
#
# These gate live trading behavior or API trust boundaries directly. None of
# them carries a hand-set-only marker (several are ordinary ALLOWED_KEYS
# tunables), which is precisely why they need naming here: the marker sweep
# alone would miss every one.
SAFETY_CRITICAL_KEY_REASONS: dict[str, str] = {
    "ADVISORY_ONLY": (
        "The execution quarantine. Default True; when True, ALL broker order "
        "submission is suppressed. AGENTS.md §2 calls this load-bearing "
        "safety infrastructure, not a feature flag to casually flip. A "
        "silent False here is the single highest-consequence write in the "
        "whole settings surface."
    ),
    "DRY_RUN": (
        "The second execution quarantine — OrderManager._submit_with_retry "
        "checks intent.dry_run before touching any broker, and that "
        "manager-level check is the authoritative one (CLAUDE.md). Turning "
        "it off is what makes logged orders become submitted orders."
    ),
    "ROBINHOOD_EXECUTION_MODE": (
        "off | review | live. Moving this to 'live' is what lets the "
        "Robinhood execution bridge place real orders; AGENTS.md §2 lists it "
        "alongside ADVISORY_ONLY and the kill switch as one of the "
        "independent execution gates that must not be weakened."
    ),
    "PAPER_TRADING": (
        "The platform-wide paper/live posture. False is 'going live' "
        "(execution/broker_selection.py::is_going_live): the automated "
        "pipeline stops placing paper orders and real money moves only "
        "through the Robinhood queue. It sits beside ADVISORY_ONLY and "
        "DRY_RUN as one of the execution-posture switches, and CLAUDE.md "
        "lists it among the real-money keys whose change needs the operator, "
        "so a silent flip needs typed confirmation too (sw001, "
        "docs/known_issues/sweep_safety_gate_fixes_2026_11.md)."
    ),
    "ROBINHOOD_MAX_NOTIONAL_PER_ORDER": (
        "Dollar cap on every real-money Robinhood order the queue builds "
        "(execution/queue_builder.py) and the agentic preflight checks; 0 = "
        "unset, which makes the preflight veto every BUY. Raising it lets a "
        "single real order grow, so it is the same risk class as "
        "ROBINHOOD_MIN_NOTIONAL_PER_ORDER (already typed-confirmation) and "
        "needs the same confirmation (sw001)."
    ),
    "ROBINHOOD_MIN_NOTIONAL_PER_ORDER": (
        "Dollar floor for a real-money Robinhood BUY: the queue rounds a sized "
        "BUY below it UP to it when it fits under ROBINHOOD_MAX_NOTIONAL_PER_ORDER, "
        "the advisory 5% single-name cap and buying power (else drops the BUY; "
        "never for a BUY sized at 0). Unlike the cap, which can only shrink an "
        "order, this can enlarge one past what the risk sizing chose, so a "
        "silent raise is a real-money change and needs typed confirmation."
    ),
    "DAEMON_AGENTIC_QUEUE_MODE": (
        "off | shadow | primary. Decides which process writes the Robinhood "
        "execution queue the robinhood-execution skill places orders from. "
        "'primary' (step 5.3) hands the real queue to the orchestrator "
        "daemon, so a silent flip changes where real trade proposals come "
        "from. Same risk class as ROBINHOOD_EXECUTION_MODE, hence typed "
        "confirmation."
    ),
    "DYNAMIC_SIGNAL_WEIGHTS_MODE": (
        "off | shadow | on. 'on' applies the dynamic per-module weight "
        "multipliers (signals/dynamic_weights.py) to every live entry score, "
        "so a silent flip changes which symbols score BUY/SELL and what the "
        "pipeline trades. Shadow (the default) only records them. Typed "
        "confirmation, same as the other trading-behavior mode switches."
    ),
    "MACRO_REGIME_GATE_ENABLED": (
        "The recession/credit-event BUY veto. When True, "
        "MacroEconomicDTO.killSwitch (Sahm Rule >= 0.5, VIX > 30, or HY OAS "
        "> 6%) vetoes new BUY orders. Setting it False bypasses that veto "
        "entirely — and scripts/preflight_check.py treats gate-off as a "
        "BLOCKING pre-live failure when PAPER_TRADING=False, which is the "
        "repo's own statement that this is not a routine toggle."
    ),
    "HMM_REGIME_CALIBRATION_ENABLED": (
        "Replaces the HMM risk-on probability that four consumers read at "
        "once: the regime sizing multiplier, the RISK ON downgrade, the "
        "RECESSION kill-switch agreement and the risk gate's hmm_regime BUY "
        "veto. True switches all four to the calibrated measure (mean-labelled "
        "states, tempered filtered posteriors, sideways weighted by "
        "HMM_SIDEWAYS_RISK_WEIGHT), which can loosen the BUY veto and raise "
        "position size on real-money orders, so it needs the same typed "
        "confirmation as MACRO_REGIME_GATE_ENABLED."
    ),
    "HMM_REGIME_GATE_MODE": (
        "Decides whether a bear (HMM risk-off) regime blocks new long entries "
        "('block') or lets them through at reduced size ('size_down'). It "
        "switches four BUY gates at once: the risk gate's hmm_regime veto, the "
        "agentic preflight's REGIME_RISK_OFF veto, the regime sizing floor and "
        "the advisory macro penalty, so a silent flip changes what reaches the "
        "paper ledger and the Robinhood queue. Typed confirmation, same class "
        "as MACRO_REGIME_GATE_ENABLED."
    ),
    "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED": (
        "A BUY veto in the agentic Robinhood preflight: re-reads the live HMM "
        "risk-on probability and macro regime and vetoes BUYs on risk-off, a "
        "regime worsening since the intent was queued, or an unavailable "
        "reading. Same risk class as MACRO_REGIME_GATE_ENABLED: a silent flip "
        "to False removes that veto from real-money orders."
    ),
    "BROKER_BACKEND": (
        "Selects which broker receives the pipeline's orders. Since Alpaca "
        "was removed (2026-09-30) 'fmp_paper' (a local SQLite paper ledger "
        "via execution/fmp_paper_broker.py -- no order ever reaches a real "
        "market) is the only accepted value, and "
        "execution/broker_selection.py::resolve_broker_backend() returns None "
        "(no automated orders at all) when the run is going live "
        "(ADVISORY_ONLY=False and PAPER_TRADING=False). Kept under typed "
        "confirmation because it is still the one field that names where "
        "the pipeline's orders go, matching the justification "
        "MACRO_REGIME_GATE_ENABLED gets in this same dict."
    ),
    "LIVE_TRADE_EXECUTION_ENABLED": (
        "Master switch for broker_live_execution_mcp.py's execute_live_trade/"
        "confirm_live_trade tool pair -- the only MCP-driven path that can "
        "submit an order through the configured broker. A silent flip here is what lets that "
        "path attempt order submission at all."
    ),
    "LIVE_TRADE_APPROVAL_ENABLED": (
        "Gates the only endpoints that can move a live-trade proposal's "
        "status to 'approved' (POST /pilots/execution/{token}/approve and "
        ".../reject on the Pilots API). Without this on, confirm_live_trade "
        "can never find an approved proposal to execute regardless of "
        "LIVE_TRADE_EXECUTION_ENABLED."
    ),
    "FMP_BARS_ENABLED": (
        "Its own field description says to read FMP_BARS_ADJUSTMENT before "
        "enabling, because an adjustment-convention mismatch corrupts every "
        "return series, indicator, GARCH fit and backtest — PLAUSIBLY, with "
        "nothing failing loudly. CLAUDE.md makes scripts/verify_fmp_bars.py "
        "a hard gate before this is ever flipped on live."
    ),
    "FMP_BARS_ADJUSTMENT": (
        "The single highest-risk value in the FMP integration. 'light' and "
        "'full' are SPLIT-ONLY while the incumbent yfinance path is split "
        "AND dividend adjusted, so 'full' is the obvious-looking pick and it "
        "is wrong. Worse, price_bars has a (symbol, date) PK, so changing "
        "this against an existing DB SPLICES two adjustment conventions into "
        "one series at the cutover date — which no test catches."
    ),
    "FMP_USAGE_METER_ENABLED": (
        "Turns off the FMP byte ledger, bulk-job admission and the EOD runaway "
        "cap together: bulk jobs then run unmetered against an account whose "
        "rolling 30-day data limit cut off every feed on 2026-11-30."
    ),
    "FMP_PLAN_30D_LIMIT_MB": (
        "The base plan limit admission budgets against. Too high lets bulk jobs "
        "spend past FMP's data limit, which refuses every FMP feed (quotes, bars, "
        "fundamentals) until the window rolls; a boost belongs in the boost pair."
    ),
    "FMP_PLAN_BOOST_MB": (
        "Raises the limit in force until FMP_PLAN_BOOST_UNTIL; a wrong value lets "
        "jobs spend a boost the account does not have."
    ),
    "FMP_PLAN_BOOST_UNTIL": (
        "When the boost stops counting. A date later than the real end leaves "
        "December's downloads in the window once the plan drops back to the base."
    ),
    "FMP_BULK_DAILY_BUDGET_MB": (
        "Per-night cap on bulk FMP downloads; raising it lets one job spend days "
        "of the 30-day data limit at once."
    ),
    "FMP_BULK_WEEKLY_BUDGET_MB": (
        "Per-week cap on bulk FMP downloads; same risk as the daily budget."
    ),
    "CORS_ALLOWED_ORIGINS": (
        "Security-relevant without being a credential: it decides which "
        "browser origins the State API and Pilots API accept requests from. "
        "Read at module scope by five separate API modules "
        "(control_api / data_api / metrics_api / pilots_api / state_api), so "
        "a change is also only half-observable in a running process."
    ),
    # -- 2026-08-08: moved here from HAND_SET_ONLY_KEYS (PR #630 audit) ------
    # These 12 are the fail-closed write/execution master switches that used
    # to be EXCLUDED_FROM_GUI (then in gui/env_io.py, now shared/env_io.py) +
    # this module's source (a). Per
    # explicit operator decision, "not secret" is now sufficient for
    # GUI-writability on its own, so none of them is hand-set-only anymore —
    # but each still gates a real side effect a silent flip would be bad for,
    # so they land here instead of being dropped from DANGEROUS_KEYS
    # entirely: still confirmation-required on write, now via ALLOWED_KEYS
    # rather than via being unreachable. Reasons kept short since the full
    # rationale for each already lives in its own settings.py Field comment
    # and api/pilots_api.py `require_*_enabled` docstring.
    "AI_GENERATION_API_ENABLED": (
        "Master gate for api/data_api.py's three paid Claude/Gemini/Opal "
        "generation endpoints, which are otherwise reachable over a "
        "fail-open HTTP API. A silent flip turns on real, billed external "
        "API calls triggerable by anyone who can reach the Data API."
    ),
    "AUTOMATION_WRITES_ENABLED": (
        "Gates POST /automation/resume, which re-enables live order "
        "submission after ADVISORY_ONLY was previously engaged — a silent "
        "flip re-arms order flow the operator may have paused deliberately."
    ),
    "BROKERAGE_REFRESH_ENABLED": (
        "Gates POST /brokerage/refresh, a real live login against the "
        "operator's actual brokerage account bypassing the daily cache — "
        "not a simulated or sandboxed action."
    ),
    "ROBINHOOD_SCHEDULED_LOGIN_ENABLED": (
        "Makes the orchestrator daemon start a real Robinhood device-approval "
        "login against the operator's actual brokerage account every "
        "weekday at ROBINHOOD_SCHEDULED_LOGIN_TIME_ET, pushing an approval "
        "prompt to their phone -- same risk class as BROKERAGE_REFRESH_ENABLED, "
        "but unattended and recurring."
    ),
    "COMMAND_EXECUTION_ENABLED": (
        "The highest-risk flag in this group: enables the 'command' job "
        "type on POST /jobs, which can execute the global kill switch, a "
        "forced Robinhood re-login, or arbitrary flags to the "
        "orchestrators via a manifest-listed CLI target."
    ),
    "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED": (
        "Bridges simulated PaperAccountStore closed trades into the real "
        "transactions_store 'trades' ledger (default ON since 2026-09, "
        "allowlisted model equity trades only), which has no paper/live "
        "discriminator column and feeds strategy_engine.py's Kelly sizing, "
        "main_orchestrator.py, and MCP reporting tools -- "
        "toggling it changes what those consumers learn from and report."
    ),
    "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY": (
        "Keeps automated paper BUYs flowing at PAPER_PIPELINE_PROBE_WEIGHT when "
        "measured Kelly sizes them to zero; those trades are bridged into the "
        "'trades' ledger production Kelly learns from (paper ledger only, never "
        "the Robinhood queue)."
    ),
    "PAPER_PIPELINE_FLAT_PROBE_SIZING": (
        "Sizes every automated main_pipeline paper BUY at PAPER_PIPELINE_PROBE_WEIGHT "
        "instead of its Kelly Target (rule study S6's adoption key; paper ledger only, "
        "never the advisory path or the Robinhood queue). Those trades' closes feed the "
        "'trades' ledger production Kelly reads and the feature-freeze trade count."
    ),
    "PAPER_PIPELINE_TRAILING_STOP_ENABLED": (
        "Adds automated closes of main_pipeline paper positions on a trailing stop "
        "(high-water mark - ATR multiple x ATR; rule study S5's arm B adoption key; paper "
        "ledger only, never the advisory path or the Robinhood queue). It changes which "
        "paper trades close and when, so the closes the 'trades' ledger production Kelly "
        "reads and the feature-freeze trade count."
    ),
    "PAPER_PIPELINE_TIME_STOP_SESSIONS": (
        "Adds automated closes of main_pipeline paper positions held N NYSE sessions "
        "(a time stop; rule study S5's arm C adoption key; paper ledger only, never the "
        "advisory path or the Robinhood queue). On its first cycle it can close every open "
        "position already past its due date. It changes which paper trades close and when, "
        "so the closes the 'trades' ledger production Kelly reads and the feature-freeze "
        "trade count."
    ),
    "PAPER_PIPELINE_PROBE_WEIGHT": (
        "Turns on automated cold-start paper orders (a fraction of paper equity "
        "per zero-Kelly BUY). Their closed trades are bridged into the "
        "transactions_store 'trades' ledger that production Kelly sizes from "
        "(as allowlisted main_pipeline model trades), so changing it changes "
        "what live sizing learns from -- same blast radius as "
        "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED."
    ),
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": (
        "Changes which automated main_pipeline paper BUYs are placed each day "
        "(and in what order). Those trades' closes are bridged into the "
        "transactions_store 'trades' ledger that production Kelly reads, and "
        "they are the measured sample the feature freeze waits on."
    ),
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": (
        "Changes which automated main_pipeline paper BUYs are placed (a sector "
        "concentration cap). Same blast radius as "
        "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY."
    ),
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE": (
        "Adds automated closes of main_pipeline paper positions on a price "
        "stop. Those closes feed the 'trades' ledger production Kelly reads "
        "and the feature-freeze trade count."
    ),
    "PAPER_PIPELINE_REGIME_VETO_ENABLED": (
        "Withholds automated main_pipeline paper BUYs in risk-off regimes. Those "
        "trades' closes feed the 'trades' ledger production Kelly reads and the "
        "feature-freeze trade count."
    ),
    "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER": (
        "Changes the size of automated main_pipeline paper BUYs in a bear regime. "
        "Those trades' closes feed the 'trades' ledger production Kelly reads and "
        "the feature-freeze trade count."
    ),
    "RULE_STUDY_AUTO_ADOPT_ENABLED": (
        "Lets the rule-study promotion job change allowlisted main_pipeline paper "
        "entry/exit settings (caps, run-up cap, ATR stop, paper regime floor, "
        "paper regime veto, flat probe sizing, trailing stop and time stop) without a "
        "typed confirmation, when a pre-registered study's frozen read says ADOPT."
    ),
    "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": (
        "Withholds automated main_pipeline paper BUYs of a symbol recently "
        "closed by the ATR stop (or, while PAPER_PIPELINE_TRAILING_STOP_ENABLED is "
        "on, by the trailing stop). Same blast radius as "
        "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY."
    ),
    "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS": (
        "Withholds automated main_pipeline paper BUYs near a scheduled earnings "
        "date, and every BUY when the earnings table is unreadable or stale. "
        "Same blast radius as PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY."
    ),
    "PAPER_PIPELINE_MAX_RUNUP_20D": (
        "Withholds automated main_pipeline paper BUYs whose 20-day run-up is "
        "above the threshold or unmeasured. Same blast radius as "
        "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY."
    ),
    "PAPER_PIPELINE_SKIP_REGIME_GATES": (
        "Lets automated main_pipeline paper BUYs through the macro kill switch "
        "and the HMM risk-off veto (paper ledger only; the advisory path and the "
        "Robinhood queue keep both). Same blast radius as "
        "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY."
    ),
    "RISK_GATE_VALIDATION_OWNER_ENABLED": (
        "Withholds EVERY automated main_pipeline paper BUY while the live "
        "configuration's paper-rules validation fails, is stale or is missing "
        "(fail closed), which stops new paper trades and so the feature-freeze "
        "count. Exits always run."
    ),
    "DEAD_LETTER_RETRY_ENABLED": (
        "Gates POST /dead-letter/retry, which triggers a full "
        "orchestrator-daemon cycle (network calls, a fresh data fetch, a "
        "real advisory evaluation of the whole universe, and the broker "
        "step when ADVISORY_ONLY=false) and rewrites dead_letter.json."
    ),
    "GENERAL_SETTINGS_WRITES_ENABLED": (
        "Gates PUT /settings/tunables — Kelly sizing, risk-gate, and "
        "forecasting knobs that change how large a position gets and when "
        "the risk gate blocks an order."
    ),
    "LLM_WRITES_ENABLED": (
        "Gates PUT /llm/setting — which LLM provider narrates a rationale "
        "and whether the Gravity AI runner / Opal research agent can fire."
    ),
    "MACRO_GATE_WRITES_ENABLED": (
        "Gates PUT /observability/macro-gate, the write path for "
        "MACRO_REGIME_GATE_ENABLED itself — the recession/credit-event "
        "BUY-veto bypass. A silent flip here silently removes that veto."
    ),
    "MCP_OAUTH_ENABLED": (
        "Decides whether investyo_mcp_server.py's OAuth authorization-server "
        "endpoints (/register, /authorize, /token, /revoke) are live. RFC "
        "7591 dynamic client registration is unauthenticated by design, so "
        "the flag alone does not gate access — MCP_OAUTH_PASSWORD, checked "
        "at the /login form, is the real trust boundary once a client can "
        "register itself and start an auth flow."
    ),
    "MCP_OAUTH_MULTI_USER_ENABLED": (
        "Switches the OAuth /login form from the single-passphrase check "
        "(MCP_OAUTH_PASSWORD) to per-user credentials in oauth_users "
        "(mcp_oauth_store.py). Flipping it changes WHICH AUTHENTICATION "
        "MECHANISM governs the whole OAuth server — the same risk class "
        "MCP_OAUTH_ENABLED itself already carries."
    ),
    "PROMPT_REGISTRY_WRITES_ENABLED": (
        "Gates PUT /prompts/pin, which changes WHICH PROMPT TEXT THE "
        "PLATFORM ACTUALLY RUNS — a real behavioral change, not a config "
        "tunable."
    ),
    "RAG_QUERY_API_ENABLED": (
        "Gates POST /rag/query, a paid external LLM call otherwise "
        "reachable behind the command token alone — same risk class as "
        "AI_GENERATION_API_ENABLED."
    ),
    "STRATEGY_WRITES_ENABLED": (
        "Gates PUT /strategy/modules — signal weights and the "
        "disabled-module set, which changes WHAT THE PLATFORM RECOMMENDS."
    ),
    "FORECAST_BACKFILL_ENABLED": (
        "Gates POST /pilots/forecast_backfill/run and "
        "POST /pilots/forecast_backfill/cancel/{job_id}, which retrain and "
        "overwrite production ml/models/meta_*.pkl files read by live "
        "inference — a real change to what the platform's scoring is "
        "trained on, not a config toggle."
    ),
    "META_LABELING_BACKFILL_BRIDGE_ENABLED": (
        "Master switch for the Forecast Backfill screen's live meta-labeler bridge. "
        "Direct change to the live position-sizing gate surface, allowing screen-trained "
        "models to gate real sizing if they pass PBO/DSR checks."
    ),
    "JULES_ENABLED": (
        "Enables the Jules third-party autonomous coding-agent integration "
        "(data/jules_client.py) -- when on, dispatch_jules_task can make Jules "
        "write code and open a real, unsupervised PR on the operator's "
        "actual GitHub repo. Unlike the other flags in this group there is "
        "no internal Stockpy command-token boundary protecting this action; "
        "the per-call confirm=True argument is the only remaining gate."
    ),
}

SAFETY_CRITICAL_KEYS: frozenset[str] = frozenset(SAFETY_CRITICAL_KEY_REASONS)

# NOT included, deliberately: the 8 marker-carrying fields that are also in
# SECRET_KEYS (FMP_API_KEY, FOLLOW_API_TOKEN, ORCHESTRATOR_DAEMON_TOKEN,
# PROMPT_REGISTRY_PUBLISH_TOKEN, PROMPT_REGISTRY_SIGNING_KEY,
# PROMPT_REGISTRY_TOKEN, PROMPT_REGISTRY_URL, STATE_API_TOKEN). Secrets are
# already handled by a strictly stricter, completely separate mechanism —
# masked on read, SecretWriteError on write, never editable at all. Tagging
# them "needs confirmation" would be redundant rather than wrong, and worse,
# it would blur two categories that should stay distinct: DANGEROUS_KEYS means
# "you may do this, but prove you meant it", while SECRET_KEYS means "you may
# not do this here at all". A confirmation prompt on a field the write layer
# is going to refuse anyway is a UI that teaches operators to expect a
# confirmable path to a secret. Asserted disjoint in the test module.

DANGEROUS_KEYS: frozenset[str] = HAND_SET_ONLY_KEYS | SAFETY_CRITICAL_KEYS
