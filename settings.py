"""Centralized, environment-driven runtime configuration for the InvestYo Quant Platform. All secrets, financial constants, feature flags, and machine-specific paths are sourced here via pydantic-settings (environment / .env) instead of being hardcoded across the engines and orchestrators."""

# =============================================================================
# MODULE: RUNTIME CONFIGURATION
# File: settings.py
# Description: Centralized, environment-driven runtime configuration for the
#              InvestYo Quant Platform. All secrets, financial constants, and
#              machine-specific paths are sourced here (via environment / .env)
#              instead of being hardcoded across the engines and orchestrators.
# =============================================================================

from __future__ import annotations

import hashlib
import logging
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import AliasChoices, Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict  # type: ignore

logger = logging.getLogger(__name__)

# Repo-root anchor for `.env` resolution — the SINGLE source of truth every
# other `.env` locator in the codebase must import instead of re-deriving.
# Before this, three independent mechanisms disagreed with each other:
#   (1) pydantic-settings' own `env_file=".env"` below, resolved against the
#       process CWD;
#   (2) a bare `load_dotenv()` call (main.py / main_orchestrator.py /
#       app_shell.py), which uses python-dotenv's `find_dotenv()` and walks
#       UP from the calling file's directory to filesystem root — in a git
#       worktree with no `.env` of its own, this silently finds a PARENT
#       checkout's `.env` instead;
#   (3) shared/env_io.py and data/brokerage_credentials.py, which each
#       independently re-derived a repo-root-anchored path.
# Anchoring all three to this one constant makes `.env` resolution identical
# regardless of CWD or worktree, and makes it impossible for a stray
# `load_dotenv()` to reach across into a sibling checkout.
ENV_PATH = Path(__file__).resolve().parent / ".env"

# A FRED API key was previously hardcoded in main.py / main_orchestrator.py and
# committed to git history. If the live key still equals that value it is
# compromised and MUST be rotated. We store only the SHA-256 digest of the leaked
# key (never the literal) so the platform can detect reuse without re-embedding
# the secret anywhere in the source tree.
LEAKED_FRED_KEY_SHA256 = "d18938214ce633f15694ee7d77ecf69f5ea7654615c478f5f37b968dd7e8824e"
FRED_ROTATION_URL = "https://fred.stlouisfed.org/docs/api/api_key.html"


def _sha256(value: str) -> str:
    # Not password/credential storage or verification -- this is a
    # known-leaked-value canary check (see LEAKED_FRED_KEY_SHA256 above):
    # the digest is only ever compared against ONE specific, already-public,
    # already-compromised plaintext to detect whether an operator's env
    # var still equals it. A slow/salted password hash (bcrypt/scrypt/
    # Argon2) defends a *secret* value against offline brute force; there is
    # no secret being protected here (the attacker, by definition, already
    # has the leaked plaintext), so SHA-256 is the right tool, not a
    # weakness. CodeQL's py/weak-sensitive-data-hashing query flags this
    # call anyway (alert #5) because it classifies `FRED_API_KEY` as
    # sensitive/credential-like data purely by name -- reviewed false
    # positive.
    # codeql[py/weak-sensitive-data-hashing]
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# Shared interval-validation policy for the persistent orchestrator daemon's
# live timer setter (Piece 2 of the queue-composition/live-interval-setter
# work). Three independent call sites need the SAME [min, max]-or-zero rule
# and must never drift apart: desktop/daemon_runtime.py's
# OrchestratorDaemon.set_interval (the actual runtime setter),
# api/control_api.py's PUT /interval pydantic body, and
# api/pilots_api.py's PUT /automation/schedule/interval pydantic body. They
# can't share a validator by importing each other (control_api.py must not
# import pilots_api.py; importing desktop.daemon_runtime into pilots_api.py
# would drag main_orchestrator into a module whose own AST guard forbids the
# heavy engines) -- but all three already import this module, so the shared
# policy lives here instead. 0 always means "disabled" (no timer, on-demand
# only); any nonzero value must fall in [INTERVAL_MIN_SECONDS,
# INTERVAL_MAX_SECONDS] -- a sub-60s interval would fire faster than a cycle
# can complete (degenerate, not dangerous: trigger_run() just returns
# ALREADY_RUNNING every time), and there's no reason to allow it.
INTERVAL_MIN_SECONDS = 60
INTERVAL_MAX_SECONDS = 86400


def validate_interval_seconds(v: int) -> int:
    """Shared validation for a daemon-timer interval value in seconds.

    Raises ``ValueError`` (not a bespoke exception type) so it can be reused
    verbatim inside a pydantic ``field_validator`` (pydantic wraps a
    ``ValueError`` raised inside a validator into its own ``ValidationError``
    automatically) as well as from a plain setter with no pydantic involved.
    """
    if v != 0 and not (INTERVAL_MIN_SECONDS <= v <= INTERVAL_MAX_SECONDS):
        raise ValueError(
            f"interval_seconds must be 0 or in [{INTERVAL_MIN_SECONDS}, "
            f"{INTERVAL_MAX_SECONDS}], got {v}"
        )
    return v


# Bounds for settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS -- see that field's
# docstring for the full shutdown-budget ladder this bounds the TOP of.
# 0 is rejected deliberately: it would make every join/poll instant, i.e. an
# unconditional SIGKILL-equivalent, which is the opposite of this setting's
# purpose. 120s is a generous ceiling -- past that, "graceful shutdown" has
# stopped being meaningfully different from "just SIGKILL it".
DAEMON_SHUTDOWN_TIMEOUT_MIN_SECONDS = 1.0
DAEMON_SHUTDOWN_TIMEOUT_MAX_SECONDS = 120.0


def validate_daemon_shutdown_timeout(v: float) -> float:
    """Shared validation for settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS.

    Mirrors validate_interval_seconds's shape (plain ValueError, reusable
    both inside a pydantic field_validator and from a plain setter).
    """
    if not (DAEMON_SHUTDOWN_TIMEOUT_MIN_SECONDS <= v <= DAEMON_SHUTDOWN_TIMEOUT_MAX_SECONDS):
        raise ValueError(
            f"DAEMON_SHUTDOWN_TIMEOUT_SECONDS must be in "
            f"[{DAEMON_SHUTDOWN_TIMEOUT_MIN_SECONDS}, {DAEMON_SHUTDOWN_TIMEOUT_MAX_SECONDS}], got {v}"
        )
    return v


def parse_scheduled_login_time(value: object) -> Optional[tuple[int, int]]:
    """Parse ``settings.ROBINHOOD_SCHEDULED_LOGIN_TIME_ET`` ("HH:MM", 24-hour,
    US/Eastern) into ``(hour, minute)``, or ``None`` when it isn't a valid
    time. Never raises -- an invalid value means "scheduled login disabled"
    (the daemon hook logs a warning), never a crash at settings load."""
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


class Settings(BaseSettings):
    """Single source of truth for runtime configuration.

    Values are resolved (in precedence order) from: explicit init kwargs,
    environment variables, then a local ``.env`` file, then the defaults below.
    Field names are case-insensitive (``FRED_API_KEY`` / ``fred_api_key``).
    """

    model_config = SettingsConfigDict(
        env_file=ENV_PATH,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # =========================================================================
    # FIELD SECTIONS (in declaration order below)
    # -------------------------------------------------------------------------
    #   1.  Secrets / credentials .............. FRED, FMP, State API token
    #   2.  Market-data layer .................. provider, cache TTLs
    #   3.  (retired 2026-11: legacy ROBINHOOD_USERNAME/PASSWORD client)
    #   4.  Robinhood — portfolio login ........ RH_USERNAME/PASSWORD, device-approval login timeouts
    #   5.  Order management / broker .......... DRY_RUN, ADVISORY_ONLY, webhook
    #   6.  Pre-trade risk gate ................ correlation, loss limit, HMM
    #   7.  Kill switch ........................ FLATTEN_ON_KILL
    #   8.  Observability / alerts ............. Discord/Slack/email/SMTP, dash
    #   9.  Key rotation / preflight dates ..... paper-start, FRED rotated
    #   10. Financial constants ................ risk-free, premium, heat
    #   11. Position sizing .................... Kelly, vol-target, leverage caps
    #   12. Runtime / IO ....................... OUTPUT_DIR, tickers, log, concurrency, CORS origins
    #   13. Signal weights ..................... flat + regime overrides + disabled
    #   14. Multifactor ........................ microcap threshold
    #   15. Meta-labeling ...................... min-confidence hard gate
    #   16. Historical persistence ............. store flag, backfill, refresh
    #   17. Forecast skill weighting ........... window, min-obs
    #   18. Macro regime gate .................. MACRO_REGIME_GATE_ENABLED
    #   19. Snapshot diff / Δ-band ............. history days, conviction delta
    #   20. Symbol watch alerts ................ WATCH_RULES_FILE
    #   21. Rationale verbosity ................ standard | verbose
    #   22. News catalyst ...................... lookback, FinBERT, earnings gate
    #   23. Correlation clusters ............... lookback, threshold
    #   24. Dual-momentum overlay .............. safe/risky assets
    #   25. Financial Modeling Prep ............ key, client tuning, 8 feed gates
    #
    # NOTE: field names are intentionally FLAT (e.g. settings.KELLY_CAP). The
    # sections are documentation only — do NOT nest fields into sub-models, as
    # ~200 call sites and the .env contract depend on the flat names.
    # =========================================================================

    # --- 1. Secrets / credentials (resolved from the environment) ---
    # FRED is required for *live* macro data. It is left empty by default so the
    # platform can still import and fall back to MockDataEngine; the live path
    # calls ``ensure_fred_configured()`` to fail clearly when it is missing.
    FRED_API_KEY: str = Field(
        default="", description="FRED API key. Required for live macroeconomic data."
    )
    FRED_REQUEST_TIMEOUT_SECONDS: float = Field(
        default=10.0,
        description=(
            "Per-request socket timeout (seconds), scoped narrowly via "
            "socket.setdefaulttimeout() around DataEngine's fredapi calls "
            "(fetch_macro_raw_detailed/fetch_macro_history) -- "
            "fredapi.Fred.get_series() calls a bare urlopen() with no timeout "
            "parameter and no session-injection hook (confirmed against the "
            "installed library source), so a stalled FRED connection used to "
            "block forever with no way to recover (see "
            "docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md). "
            "Mirrors FMP_TIMEOUT_SECONDS' per-request scope, NOT "
            "FMP_MAX_SECONDS_PER_CYCLE's whole-cycle budget -- "
            "fetch_macro_history() issues 9 series calls (8 required + the "
            "optional SAHMREALTIME), so its worst case is 9x this value."
        ),
    )
    PAPER_TRADING: bool = Field(
        default=True,
        # ALPACA_PAPER is the pre-2026-09-30 name (Alpaca was removed); an
        # existing .env keeps working. PAPER_TRADING wins when both are set.
        validation_alias=AliasChoices("PAPER_TRADING", "ALPACA_PAPER"),
        description=(
            "Platform-wide paper/live posture. True = paper. When False (going "
            "live), the automated pipeline places NO orders "
            "(execution/broker_selection.py::is_going_live); real money moves "
            "only through the Robinhood execution queue with per-trade "
            "confirmation. Also read as ALPACA_PAPER for older .env files."
        ),
    )

    FMP_PAPER_STARTING_CASH: float = Field(
        default=1000000.0,
        description="Starting cash balance seeded into a fresh FMPPaperBroker "
        "virtual account (data/paper_account_store.py) the first time it's "
        "constructed. Only takes effect when BROKER_BACKEND='fmp_paper'. Default "
        "$1,000,000 since 2026-11-25 (operator: the live account was topped up "
        "from about $100k to about $1M; changing it never re-seeds an existing "
        "account).",
    )
    # --- Paper-lab ledger (execution/paper_lab_ledger.py, 2026-11-25) ---
    # The paper lab's sleeves (docs/experiments/lab_README.md, lab/<group>/<arm>)
    # trade a SEPARATE paper ledger: its own database file and its own cash,
    # never the main FMP paper account above. Paper only; no real money.
    PAPER_LAB_LEDGER_ENABLED: bool = Field(
        default=True,
        description=(
            "Open the separate paper-lab ledger (execution/paper_lab_ledger.py): a second "
            "paper account in its own database file (default LOCAL_DATA_ROOT/paper_lab.db) "
            "for the lab sleeves lab/<group>/<arm>. Its cash can never be spent by "
            "main_pipeline or the other sleeves, and the lab can never spend the main "
            "account's cash. Paper only: no real-money or Robinhood effect. False = no lab "
            "ledger is opened and the API reports it as disabled."
        ),
    )
    PAPER_LAB_STARTING_CASH: float = Field(
        default=100000.0,
        gt=0.0,
        description=(
            "Cash the paper-lab ledger starts with, seeded the first time the ledger is "
            "created. Like FMP_PAPER_STARTING_CASH, changing it never re-seeds an existing "
            "ledger (scripts/paper_lab_ledger.py --set-starting-cash changes it, audited, "
            "only before the lab has traded). Default $100,000 (operator, 2026-11-26): "
            "lab_README's cash check needs $80,000 if all 16 possible paper arms pass the "
            "gate at $5,000 each, plus a cushion."
        ),
    )
    PAPER_LAB_ARM_CASH: float = Field(
        default=5000.0,
        gt=0.0,
        description=(
            "Notional each lab arm starts with inside the paper-lab ledger "
            "(docs/experiments/lab_README.md rule 2: $5,000 per arm, operator 2026-11-26). "
            "Read by the lab sleeves (phase 2), not by the ledger."
        ),
    )
    PAPER_LAB_START_DATE: str = Field(
        default="2026-12-01",
        description=(
            "ISO date (YYYY-MM-DD) of the first session the lab sleeves may trade. Shown by "
            "the Paper Broker screen and read by the lab sleeves (phase 2); the ledger "
            "itself trades whenever a lab order reaches it."
        ),
    )
    LAB_SLEEVES_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper-trade the paper lab's eligible arms (LabSleeveStep, execution/lab_sleeves.py) on "
            "the separate paper-lab ledger, from PAPER_LAB_START_DATE, toward the target books the "
            "nightly lab_scheduler sleeve stage froze (the backtest's own rule), at the first "
            "regular-hours cycle of each fill day. Paper lab ledger only: never the main paper "
            "account, the feature freeze, Kelly or main_pipeline's risk context; never real money. "
            "False = no lab order is placed (positions are held; targets, marks and the safety "
            "stops keep running)."
        ),
    )
    OPTIONS_SHADOW_ENABLED: bool = Field(
        default=True,
        description=(
            "Save one SPY option-chain snapshot per session and run the no-cash option shadow book "
            "of study O1 (OptionsShadowStep, execution/options_shadow.py), in its own database. No "
            "order, no cash, never the paper account, Kelly or Robinhood. False = nothing is "
            "recorded, settled or entered."
        ),
    )
    PAPER_LAB_MAX_ORDER_RATE_PER_MIN: int = Field(
        default=60,
        ge=1,
        le=600,
        description=(
            "Order-rate limit (orders per rolling minute) for the lab sleeves' own PreTradeRiskGate "
            "and pacer, on the separate paper-lab ledger only (operator, 2026-11-27). The first fill "
            "day can need about 950 orders. The main account's MAX_ORDER_RATE_PER_MIN is not "
            "changed by this."
        ),
    )
    PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN: int = Field(
        default=60,
        ge=1,
        le=600,
        description=(
            "Order-rate limit (orders per rolling minute) for the forward-test, signal-module "
            "and S3 rule-arm paper sleeves' own PreTradeRiskGate and pacer. Paper only. At the "
            "main account's 10 a minute a 24-order cycle spent about 110 s waiting. The main "
            "account's MAX_ORDER_RATE_PER_MIN is not changed by this."
        ),
    )
    PAPER_LAB_DATABASE_URL: Optional[str] = Field(
        default=None,
        description=(
            "Optional SQLAlchemy URL for the paper-lab ledger's own database. None = "
            "sqlite file LOCAL_DATA_ROOT/paper_lab.db when the main database is SQLite; "
            "required when DATABASE_URL is Postgres (otherwise the lab ledger is "
            "unavailable). Never the main database: that URL is refused. May embed "
            "credentials; never logged."
        ),
    )

    # --- Agent paper test (study A1, execution/paper_agent_ledger.py) ---
    # An AI agent's picks against a no-agent twin, on their own paper ledger.
    # Paper only; no real money, no Robinhood.
    AGENT_PAPER_ENABLED: bool = Field(
        default=True,
        description=(
            "Run the agent paper test (study A1): the agent/picks and agent/twin arms on "
            "their own paper ledger (default LOCAL_DATA_ROOT/paper_agent.db). Paper only. "
            "False = its ledger is not opened and nothing of the test runs, exits included."
        ),
    )
    PAPER_AGENT_ARM_CASH: float = Field(
        default=25000.0,
        gt=0.0,
        description=(
            "Cash per arm of the agent paper test. The ledger is seeded with twice this the "
            "first time it is created; changing it never re-seeds an existing ledger."
        ),
    )
    PAPER_AGENT_MAX_ORDER_RATE_PER_MIN: int = Field(
        default=60,
        ge=1,
        le=600,
        description=(
            "Order-rate limit (orders per rolling minute) on the agent paper test's own "
            "ledger. The main account's MAX_ORDER_RATE_PER_MIN is not changed by this."
        ),
    )
    PAPER_AGENT_DATABASE_URL: Optional[str] = Field(
        default=None,
        description=(
            "Optional SQLAlchemy URL for the agent paper test's own database. None = "
            "sqlite file LOCAL_DATA_ROOT/paper_agent.db when the main database is SQLite; "
            "required when DATABASE_URL is Postgres. Never the main, lab or sleeves "
            "database: those are refused. May embed credentials; never logged."
        ),
    )

    # --- Paper-sleeves ledger (execution/paper_sleeves_ledger.py, 2026-12-01) ---
    # The forward-test, signal-module and rule-arm paper sleeves move to their own
    # paper ledger (own database file, own cash) from PAPER_SLEEVES_LEDGER_SWITCH_DATE
    # (default 2026-12-07, operator 2026-11-30). Before that date every sleeve keeps
    # trading the main paper account as before. Paper only.
    PAPER_SLEEVES_LEDGER_ENABLED: bool = Field(
        default=True,
        description=(
            "Open the separate paper-sleeves ledger (execution/paper_sleeves_ledger.py): a "
            "paper account in its own database file (default LOCAL_DATA_ROOT/paper_sleeves.db) "
            "for the forward-test, signal-module and rule-arm sleeves. It accepts only sleeve "
            "ids. Paper only: no real-money or Robinhood effect. False = no sleeves ledger is "
            "opened; once the switch date has passed that means no new sleeve entries anywhere "
            "(the main account refuses them) while exits of positions still on the main "
            "account keep working."
        ),
    )
    PAPER_SLEEVES_STARTING_CASH: float = Field(
        default=1_000_000.0,
        gt=0.0,
        description=(
            "Cash the paper-sleeves ledger starts with, seeded the first time the ledger is "
            "created. Changing it never re-seeds an existing ledger "
            "(scripts/paper_sleeves_ledger.py --set-starting-cash changes it, audited, only "
            "before the ledger has traded). Default $1,000,000 (operator, 2026-11-30): about "
            "14% headroom over the sleeves' peak use (forward tests ~$300k, module sleeves "
            "~$285k, rule arms ~$270k). No cash is moved out of the main account."
        ),
    )
    PAPER_SLEEVES_LEDGER_SWITCH_DATE: Optional[str] = Field(
        default="2026-12-07",
        description=(
            "ISO date (YYYY-MM-DD, ET session) from which paper-sleeve ENTRIES trade only on "
            "the paper-sleeves ledger: the main account refuses a sleeve fill that opens or "
            "adds exposure, while sleeve positions already on the main account still exit "
            "there. Default 2026-12-07 (operator, 2026-11-30); None/empty = not switched: "
            "every sleeve trades the main account as before. Once the first cycle on or after the date records its switch marker in "
            "the main database, moving the date later or clearing it cannot reopen main "
            "entries. Read at process start only (a change mid-session would split one "
            "session's routing across two ledgers): set it in .env and restart the daemon "
            "before the date; the webapp settings editors do not offer it."
        ),
    )
    PAPER_SLEEVES_DATABASE_URL: Optional[str] = Field(
        default=None,
        description=(
            "Optional SQLAlchemy URL for the paper-sleeves ledger's own database. None = "
            "sqlite file LOCAL_DATA_ROOT/paper_sleeves.db when the main database is SQLite; "
            "required when DATABASE_URL is Postgres (otherwise the sleeves ledger is "
            "unavailable). Never the main or the paper-lab database: those URLs are refused. "
            "May embed credentials; never logged."
        ),
    )

    @field_validator("PAPER_SLEEVES_LEDGER_SWITCH_DATE", mode="before")
    @classmethod
    def _validate_paper_sleeves_switch_date(cls, v: Any) -> Optional[str]:
        from datetime import date as _date

        if v is None or not str(v).strip():
            return None
        try:
            return _date.fromisoformat(str(v).strip()).isoformat()
        except ValueError as exc:
            raise ValueError(
                f"PAPER_SLEEVES_LEDGER_SWITCH_DATE must be an ISO date (YYYY-MM-DD) or empty, got {v!r}"
            ) from exc

    LAB_COVERAGE_COOLING_DAYS: int = Field(
        default=0,
        ge=0,
        description=(
            "Days the lab scheduler (scripts/lab_scheduler.py) waits between freezing a lab "
            "study's coverage pass and running its one-time frozen backtest read. Default 0 "
            "(operator, 2026-11-27: \"run right away\"): the read runs in the same pass, right "
            "after its coverage freezes. A positive value gives the operator that many days to "
            "object to the coverage before any return is computed. Backtests and paper only."
        ),
    )

    @field_validator("PAPER_LAB_START_DATE")
    @classmethod
    def _validate_paper_lab_start_date(cls, v: str) -> str:
        from datetime import date as _date

        try:
            return _date.fromisoformat(str(v).strip()).isoformat()
        except ValueError as exc:
            raise ValueError(f"PAPER_LAB_START_DATE must be an ISO date (YYYY-MM-DD), got {v!r}") from exc

    BROKER_BACKEND: Literal["fmp_paper"] = Field(
        default="fmp_paper",
        description="The automated pipeline's broker backend. 'fmp_paper' "
        "(execution/fmp_paper_broker.py: fills at live FMP quotes into the local "
        "paper ledger) is the only value; Alpaca was removed 2026-09-30. Any "
        "other value is a validation error rather than a silent fallback. Real "
        "money moves only through the Robinhood execution queue.",
    )
    PAPER_BROKER_WRITES_ENABLED: bool = Field(
        default=True,
        description=(
            "Gates every write/execution endpoint on the paper broker "
            "(api/pilots_api.py's require_paper_broker_writes_enabled "
            "dependency, alongside the command token on each route): "
            "POST /pilots/paper-broker/reset and /pilots/paper-broker/order. "
            "If False, both are blocked. (The options-desk routes this also "
            "gated were archived in 2026-09, step 4b.)"
        ),
    )
    PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED: bool = Field(
        default=True,
        description=(
            "Bridge each eligible PaperAccountStore closed trade into the transactions_store "
            "'trades' ledger (via record_trade+close_trade), so sizing.kelly's win-rate/payoff "
            "estimate and evaluation_engine's MAE/MFE/calibration learn from paper fills. "
            "Defaults True (operator decision, 2026-09): paper trading is the platform's "
            "primary execution venue, so its realized outcomes are the only closed-trade "
            "history the models can learn from. Only MODEL trades are bridged "
            "(execution/model_trade_policy.py): an EQUITY trade whose strategy_id is in the "
            "MODEL_TRADE_STRATEGIES allowlist and is not an operator-EXCLUDED_TRADES row. "
            "Option contracts, non-allowlisted ids, forward-test sleeves and any strategy_id "
            "in PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES (an extra deny list: manual clicks, "
            "delta hedges, untagged legacy inventory) are recorded with "
            "bridge_status='excluded' and a reason, and never reach the ledger. Production "
            "Kelly applies the same filter again when it reads it. Note: 'trades' has no "
            "paper/live discriminator column -- bridged rows are identifiable only by their "
            "notes ('Paper bridge, ...'). Set False to stop feeding paper outcomes to the models."
        ),
    )
    FORWARD_TEST_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper-trade every variant of the SPY timing strategies in "
            "STRATEGY_REGISTRY (execution/forward_test_sleeves.py) as its own "
            "sleeve in the FMP paper account (the paper-sleeves ledger from "
            "PAPER_SLEEVES_LEDGER_SWITCH_DATE), strategy_id '<pilot>/<variant>'. "
            "Paper only: same gates as main_pipeline's paper orders (never when "
            "going live, regular US hours only, kill switch, risk gate). Sleeve "
            "trades never count toward the feature freeze, never reach "
            "transactions_store (Kelly, scoring Edge Ratio) and never enter "
            "main_pipeline's risk context."
        ),
    )
    FORWARD_TEST_SLEEVE_CASH: float = Field(
        default=20000.0,
        gt=0.0,
        description=(
            "Notional each forward-test sleeve starts with. A sleeve's equity is "
            "this plus its own realized and unrealized P&L; its target position "
            "is exposure x sleeve equity / price."
        ),
    )
    FORWARD_TEST_MAX_ACCOUNT_FRACTION: float = Field(
        default=0.30,
        gt=0.0,
        le=1.0,
        description=(
            "Ceiling on all forward-test sleeves' combined gross position value "
            "as a fraction of paper account equity: the main account's before "
            "PAPER_SLEEVES_LEDGER_SWITCH_DATE, the paper-sleeves ledger's from it "
            "(the gross then includes legacy sleeve positions still winding down "
            "on the main account). An order that would add exposure beyond it is "
            "skipped."
        ),
    )
    FORWARD_TEST_REBALANCE_BAND: float = Field(
        default=0.10,
        ge=0.0,
        le=1.0,
        description=(
            "A forward-test sleeve trades only when |target - held| x price "
            "exceeds this fraction of the sleeve's equity (going flat or "
            "flipping side always trades)."
        ),
    )
    FORWARD_TEST_SKIP_REGIME_GATES: bool = Field(
        default=True,
        description=(
            "Forward-test sleeves skip the risk gate's regime vetoes "
            "(hmm_regime and macro_kill_switch) so each sleeve trades the way "
            "its strategy was backtested (no backtest has a regime veto). The "
            "global kill switch, daily-loss limit, market hours, order-rate "
            "limit and FORWARD_TEST_MAX_ACCOUNT_FRACTION still apply. Paper "
            "only; main_pipeline has its own switch (PAPER_PIPELINE_SKIP_REGIME_GATES). "
            "False = sleeves get "
            "the regime vetoes too. Skipping macro_kill_switch also skips its "
            "missing-FRED fail-closed block; sleeves read SPY closes only, no "
            "macro data. Also applies to the signal-module sleeves "
            "(MODULE_SLEEVES_ENABLED)."
        ),
    )
    MODULE_SLEEVES_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper-trade every registered SignalModule (execution/module_sleeves.py) "
            "as its own long-only sleeve in the FMP paper account (the paper-sleeves "
            "ledger from PAPER_SLEEVES_LEDGER_SWITCH_DATE), strategy_id "
            "'module/<module>', plus a random-pick control 'module/control_random'. "
            "Once per ET session each sleeve holds the MODULE_SLEEVE_TOP_K names with "
            "the highest positive raw module score. Paper only: same gates as the "
            "forward-test sleeves (never when going live, regular US hours only, kill "
            "switch, risk gate). Sleeve trades never count toward the feature freeze, "
            "never reach transactions_store (Kelly, scoring Edge Ratio) and never "
            "enter main_pipeline's risk context."
        ),
    )
    MODULE_SLEEVE_TOP_K: int = Field(
        default=5,
        ge=1,
        le=50,
        description=(
            "Names each signal-module sleeve holds: the top K universe names by the "
            "module's raw score, strictly positive scores only (fewer positives -> "
            "fewer names, never padded). The control sleeve holds K random names."
        ),
    )
    MODULE_SLEEVE_CASH: float = Field(
        default=15000.0,
        gt=0.0,
        description=(
            "Notional each signal-module sleeve starts with. Sleeve equity is this "
            "plus its own realized and unrealized P&L; each new entry buys sleeve "
            "equity / MODULE_SLEEVE_TOP_K at the live quote."
        ),
    )
    MODULE_SLEEVE_MAX_HOLD_DAYS: int = Field(
        default=10,
        ge=1,
        le=260,
        description=(
            "Weekdays a signal-module sleeve holds a name at most; then it is sold "
            "(close_reason 'max_hold') and not re-bought that session. Names also "
            "leave when they drop out of the module's top K."
        ),
    )
    MODULE_SLEEVE_MAX_ACCOUNT_FRACTION: float = Field(
        default=0.40,
        gt=0.0,
        le=1.0,
        description=(
            "Ceiling on all signal-module sleeves' combined gross position value as "
            "a fraction of paper account equity: the main account's before "
            "PAPER_SLEEVES_LEDGER_SWITCH_DATE, the paper-sleeves ledger's from it "
            "(the gross then includes legacy positions still on the main account). "
            "An entry that would pass it is skipped. The forward-test sleeves trade "
            "earlier in each cycle (and, before the switch, main_pipeline), so they "
            "get the ledger's cash first."
        ),
    )
    RULE_ARM_SLEEVES_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper-trade every arm of each active entry-rule study (S3, "
            "execution/rule_arm_sleeves.py) as its own sleeve in the FMP paper account "
            "(the paper-sleeves ledger from PAPER_SLEEVES_LEDGER_SWITCH_DATE), "
            "strategy_id 'rulearm/<study>/<arm>', arm A included as the like-for-like "
            "control. Entries come from the cycle's main_pipeline BUY candidates under "
            "the arm's rules; exits are the live ATR stop and signal exits. Paper only: "
            "same gates as the other sleeves (never when going live, regular US hours, "
            "kill switch, risk gate). Sleeve trades never count toward the feature "
            "freeze, never reach transactions_store (Kelly) and never enter "
            "main_pipeline's risk context."
        ),
    )
    RULE_ARM_SLEEVE_CASH: float = Field(
        default=45000.0,
        gt=0.0,
        description=(
            "Notional each rule-arm sleeve starts with. Sleeve equity is this plus its "
            "own realized and unrealized P&L, net of open entry fees, and caps the "
            "sleeve's gross (each sleeve is its own budget). An entry buys "
            "RULE_ARM_SLEEVE_WEIGHT_SCALE x the arm's sizing weight x this fixed "
            "notional at the live quote, so the same decision is the same size in "
            "every sleeve. Default $45,000 (was $5,000, then $50,000 for a day on "
            "2026-11-25): six S3 run sleeves (A, B, C, F, G, H) x $45k = $270k fit "
            "under the RULE_ARM_MAX_ACCOUNT_FRACTION cap (0.30 x about $994.6k = "
            "$298.4k) with about 10% headroom, so gross_cap skips cannot hit the "
            "arms unevenly. Each buy records the cash it was sized on, so the read "
            "weights past legs by their own base."
        ),
    )
    RULE_ARM_SLEEVE_WEIGHT_SCALE: float = Field(
        default=0.25,
        gt=0.0,
        le=1.0,
        description=(
            "Common factor on every rule-arm sleeve's sizing weight. main_pipeline's "
            "real entry days put 70-82% of equity to work at once, so at 1x a sleeve "
            "fills on its first day and stops expressing its arm's rule; at 0.25 an "
            "entry day uses about 18-21% of the sleeve, so it holds about five entry "
            "days before cash binds (the sleeve read stops vetoing an arm that hits "
            "capacity on more than 10% of its entries). The same factor applies to "
            "every arm, so the comparison between arms is unchanged."
        ),
    )
    RULE_ARM_MAX_ACCOUNT_FRACTION: float = Field(
        default=0.30,
        gt=0.0,
        le=1.0,
        description=(
            "Backstop ceiling on all rule-arm sleeves' combined gross position value as "
            "a fraction of paper account equity: the main account's before "
            "PAPER_SLEEVES_LEDGER_SWITCH_DATE, the paper-sleeves ledger's from it (the "
            "gross then includes legacy positions still on the main account). Each "
            "sleeve is already limited to its own equity, so with six run sleeves of "
            "RULE_ARM_SLEEVE_CASH, $270k of a ~$1M ledger, it binds only after the "
            "sleeves gain about 10%. An entry that would pass it is skipped and counted "
            "as a capacity skip. Before the switch main_pipeline trades earlier in each "
            "cycle and sleeve buys never take the main account's cash below a 10% "
            "reserve; on the sleeves ledger there is no main_pipeline and no reserve "
            "(S3 amendment 9)."
        ),
    )
    RULE_STUDIES_ENABLED: bool = Field(
        default=True,
        description=(
            "Run the pre-registered rule studies in execution/rule_studies.py as a "
            "shadow ledger (execution/rule_shadow.py, table rule_shadow_legs): every "
            "new main_pipeline paper entry opens one virtual leg per study arm at "
            "main_pipeline's own entry price, and each leg exits on the same "
            "dashboard row by the same exit signals, differing in one exit rule "
            "only (e.g. the ATR-stop multiple). No orders, no capital: legs never "
            "touch the paper account, the feature freeze or Kelly."
        ),
    )
    RULE_STUDY_MAX_UNIVERSE_SYMBOLS: int = Field(
        default=25,
        ge=0,
        le=200,
        description=(
            "Per-study cap on how many symbols with an open rule-study shadow leg are "
            "added to the analysis universe for that leg alone (newest legs first, "
            "counted after the symbols already in the universe), so the leg still gets "
            "a dashboard row to exit on. Each active study gets its own cap, so at most "
            "cap x active studies symbols are added. A study's legs beyond its cap get "
            "no row and are reported row_lost, never guessed. 0 disables the universe "
            "addition."
        ),
    )
    RULE_STUDY_AUTO_ADOPT_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper only. When a pre-registered rule study's single frozen read says "
            "ADOPT (and, for an entry study, its frozen paper-sleeve read does not "
            "contradict the shadow), scripts/rule_study_promotion.py applies the "
            "recommended arm's one rule to the paper pipeline through the runtime-flags "
            "store, with an audit row, a push alert and a one-step rollback "
            "(execution/rule_study_promotion.py). It can only write an allowlist of "
            "paper-only PAPER_PIPELINE_* keys, never PAPER_TRADING, ADVISORY_ONLY, a "
            "Robinhood, queue-mode, notional-cap or credential key. Off: reads are "
            "checked and reported, nothing is written."
        ),
    )
    RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper shadow ledger only. When a slot under MAX_ACTIVE_STUDIES frees "
            "(an active study's shadow read froze), scripts/rule_study_queue.py "
            "activates the next queued rule study in registration order "
            "(execution/rule_studies.py::STUDY_QUEUE), with a write-once activation "
            "record, a push and a draft dated note; its collection starts the next ET "
            "day. A study whose collection code is not built is never activated. Off: "
            "the queue is reported, nothing is written. It never writes a setting, "
            "places an order or deactivates a study."
        ),
    )
    PAPER_PIPELINE_PROBE_WEIGHT: float = Field(
        default=0.0,
        ge=0.0,
        le=0.05,
        description=(
            "Paper-only cold-start sizing for the pipeline's own paper orders "
            "(BROKER_BACKEND='fmp_paper'). Kelly sizing scales in by closed trades / 30, "
            "so with no closed pipeline trades every Kelly Target is 0 and the pipeline "
            "would never place a paper order -- and so never collect the closed trades "
            "Kelly needs. When > 0, a BUY/STRONG BUY whose Kelly Target is 0 buys this "
            "fraction of paper equity instead (e.g. 0.01 = 1%). A positive Kelly Target "
            "always wins. Never applies to the Robinhood queue. "
            "0 (default) = today's behavior. A cold-start probe while the pipeline has "
            "fewer closed paper trades than Kelly needs to scale in; after that a paper "
            "floor while PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY is on. Withheld when Dual "
            "Momentum, the regime multiplier or the meta-label composite says no, or the "
            "row's vol is unmeasured; scaled by the regime multiplier; capped by "
            "MAX_PORTFOLIO_GROSS. While PAPER_PIPELINE_SKIP_REGIME_GATES is on the "
            "regime multiplier neither withholds nor scales the probe."
        ),
    )
    PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY: bool = Field(
        default=True,
        description=(
            "PAPER ONLY, never the Robinhood/advisory queue. After the cold start "
            "(>= 30 closed main_pipeline paper trades) keep PAPER_PIPELINE_PROBE_WEIGHT "
            "as a floor: a BUY whose measured Kelly Target is 0 still buys the probe "
            "weight of paper equity, so closed-trade evidence keeps arriving and a "
            "negative early Kelly estimate can recover (2026-11-23 operator decision, "
            "option b). Same guards as the cold-start probe (Dual Momentum, regime "
            "multiplier, meta-label, unmeasured vol, MAX_PORTFOLIO_GROSS, an unknown "
            "closed-trade count fails closed). Inert while PAPER_PIPELINE_PROBE_WEIGHT is "
            "0. False = the old behavior: the probe switches off at 30 closed trades and "
            "a measured zero stays zero."
        ),
    )
    # 2026-11-28 (study automation D2 S6 PR 2): rule study S6's adoption key.
    PAPER_PIPELINE_FLAT_PROBE_SIZING: bool = Field(
        default=False,
        description=(
            "PAPER ONLY, main_pipeline only; the advisory path and the Robinhood queue "
            "never read it. When on, every main_pipeline paper BUY the live path would "
            "size (a positive Kelly Target, or one the probe applies to) is sized at "
            "PAPER_PIPELINE_PROBE_WEIGHT as live applies the probe (scaled by the regime "
            "multiplier, withheld on Dual Momentum, the meta-label or unmeasured vol), "
            "under the probe's MAX_PORTFOLIO_GROSS budget; a BUY whose probe is unavailable "
            "for the cycle (probe weight 0, unknown closed-trade count, no equity) is "
            "skipped as flat_probe_unavailable (fail closed). The decision row logs "
            "sizing_source='flat_probe'. Rule study S6 (docs/experiments/s6_sizing.md) "
            "measures this rule; its ADOPT writes True through the rule-study promotion "
            "(audit row, --rollback). False (default) = today's sizing: Kelly where "
            "positive, the probe otherwise."
        ),
    )
    # 2026-11-29 (study automation D2 S5 PR 3): rule study S5's two adoption
    # keys (arm B, arm C). Both default to the control (off): only an S5 ADOPT
    # (rule-study promotion, audit row, --rollback) or the operator turns one on.
    PAPER_PIPELINE_TRAILING_STOP_ENABLED: bool = Field(
        default=False,
        description=(
            "PAPER ONLY, main_pipeline only; the advisory path and the Robinhood queue "
            "never read it. When on, every main_pipeline paper position also gets a "
            "trailing stop at its high-water mark - PAPER_PIPELINE_ATR_STOP_MULTIPLE x ATR "
            "(the ATR stop's ATR choice and bad-price guard; no trailing stop while the "
            "multiple is 0), checked after the signal exits and the fixed ATR stop "
            "(close_reason 'stop_trailing'; the stop re-entry cooldown covers it). The mark "
            "starts at the entry price (a position held before the key turned on starts "
            "there too) and is raised after each cycle's exit check by the cycle's "
            "fill-usable price (the extended-hours bid included, never the stop-check bid), "
            "behind the guard; it is kept in paper_position_exit_state. An unreadable state "
            "means no trailing or time stops that cycle (fail closed). Rule study S5's arm B "
            "(docs/experiments/s5_exit_rules.md); its ADOPT writes True. False (default) = "
            "today's exits."
        ),
    )
    PAPER_PIPELINE_TIME_STOP_SESSIONS: int = Field(
        default=0,
        ge=0,
        le=260,
        description=(
            "PAPER ONLY, main_pipeline only; the advisory path and the Robinhood queue "
            "never read it. When > 0, a main_pipeline paper position is closed "
            "(close_reason 'time_stop') on the first cycle, in any paper session, on or "
            "after the Nth NYSE session after its entry session (the entry's ET date is "
            "session 0; a half day counts as one), after the signal exits and the price "
            "stops, at a usable price inside the bad-price guard; otherwise it waits for a "
            "later cycle (the wait is counted). An unknown calendar or a position with no "
            "recorded entry time gets no time stop (never a weekday count). Never on the "
            "extended session's old quote, and not covered by the stop re-entry cooldown. "
            "Rule study S5's arm C (docs/experiments/s5_exit_rules.md); its ADOPT writes 20. "
            "0 (default) = off."
        ),
    )
    # 2026-11-23 (paper-pipeline-loosen-gates): the operator wants main_pipeline
    # trading far more on paper so outcomes can be measured in every regime.
    PAPER_PIPELINE_SKIP_REGIME_GATES: bool = Field(
        default=True,
        description=(
            "PAPER LEDGER ONLY, main_pipeline only; never the advisory path or the "
            "Robinhood queue, whose actions are unchanged. When on, the pipeline's own "
            "paper orders skip the regime vetoes: (1) a BUY/STRONG BUY the macro kill "
            "switch turned into HOLD (strategy_engine's Action_Signal_Pre_Macro column) "
            "is still a paper BUY candidate; (2) the risk gate's hmm_regime and "
            "macro_kill_switch checks are skipped for main_pipeline orders (the same "
            "mechanism as FORWARD_TEST_SKIP_REGIME_GATES). The regime SIZING still "
            "applies (operator, 2026-11-23: \"#1325 size-down governs\"): the paper "
            "probe (PAPER_PIPELINE_PROBE_WEIGHT) is scaled by the row's "
            "Regime_Multiplier (capped at 1) and withheld when it is <= 0 or missing "
            "(execution/paper_probe.py), and a positive Kelly Target always wins over "
            "the probe, never lifted to it. Exception, fail closed: when the macro data is unavailable "
            "(MacroEconomicDTO.data_unavailable) the macro kill switch still holds BUYs "
            "and still runs in the gate. The global kill switch file, daily-loss limit, "
            "market hours, order rate, position size, heat limit, MAX_PORTFOLIO_GROSS, "
            "Dual Momentum, the meta-label and the unmeasured-vol withhold all still "
            "apply. Every such entry's snapshot records regime_gates_skipped=true with "
            "the HMM risk-off probability and the macro kill switch state, so outcomes "
            "can be split by regime. False = the regime vetoes apply to paper again."
        ),
    )
    # 2026-11-20 (regime-adaptive plan, PR B): entry discipline + protective
    # stop for the pipeline's own paper orders. On by default since 2026-11-21
    # (operator: features ship on). execution/paper_entry_rules.py holds the logic; they
    # change WHICH orders go, never their size.
    PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY: int = Field(
        default=0,
        ge=0,
        le=100,
        description=(
            "Paper ledger only: at most this many new main_pipeline BUY fills per "
            "US/Eastern calendar day, counting the ones already filled today. When "
            "the cap (or the sector cap) is on, BUY candidates are tried by Kelly "
            "Target descending, then a neutral daily hash -- never by signal score. If today's "
            "count can't be read from the paper ledger, no new entries that cycle "
            "(fail closed). A BUY the risk gate or broker rejects does not use up "
            "the allowance. 0 = unlimited, the default since 2026-11-25 (operator: no "
            "entry caps; S3 arm G measures a cap of 3). Never applies to the "
            "Robinhood queue."
        ),
    )
    PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR: int = Field(
        default=0,
        ge=0,
        le=100,
        description=(
            "Paper ledger only: at most this many open main_pipeline positions per "
            "dashboard sector after a new BUY (BUYs accepted earlier in the same "
            "cycle count). A missing or blank sector is its own 'UNKNOWN' bucket "
            "and is capped like any sector, never exempt. Open positions with no "
            "dashboard row this cycle count as UNKNOWN. 0 = off, the default since "
            "2026-11-25 (operator: no entry caps; S3 arm B measures a cap of 2). Never "
            "applies to the Robinhood queue."
        ),
    )
    PAPER_PIPELINE_ATR_STOP_MULTIPLE: float = Field(
        default=2.5,
        ge=0.0,
        le=10.0,
        description=(
            "Paper ledger only: protective stop for main_pipeline positions. When "
            "> 0, a held position is fully closed (close_reason 'stop_atr') once "
            "the dashboard Price is at or below avg entry price - this multiple x "
            "ATR(14). ATR is the value recorded at entry when present, else the "
            "current dashboard ATR. No usable ATR or price -> no stop for that "
            "symbol (a warning is logged; signal exits such as RISK REDUCE still "
            "apply, and win when both fire). Runs only in regular US hours, like "
            "every pipeline paper order. Default 2.5 (on since 2026-11-21); 0 = off."
        ),
    )
    PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS: int = Field(
        default=0,
        ge=0,
        le=30,
        description=(
            "Paper ledger only, and consulted ONLY while PAPER_PIPELINE_ATR_STOP_MULTIPLE "
            "> 0 (it is by default): after a "
            "main_pipeline position is closed by the ATR stop (close_reason 'stop_atr'; "
            "also 'stop_trailing' while PAPER_PIPELINE_TRAILING_STOP_ENABLED is on, never "
            "'time_stop') on US/Eastern day D, new BUYs of that symbol are withheld through day D + this "
            "many days, so a name whose row still says BUY is not re-bought the next "
            "cycle. If the stop history can't be read, no new BUYs that cycle (fail "
            "closed). 0 = no cooldown. Default 0 (off) since 2026-11-25, operator: no entry "
            "caps; S3 amendment 8."
        ),
    )
    # 2026-11-20 (paper-losses write-up, Options 5 and 3): two more opt-in
    # entry filters for the pipeline's own paper BUYs. On by default since
    # 2026-11-21 (operator: features ship on). execution/paper_entry_rules.py holds the logic;
    # they change WHICH BUYs go, never a size, and never touch an exit.
    PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS: int = Field(
        default=0,
        ge=0,
        le=30,
        description=(
            "Paper ledger only, main_pipeline only: withhold a new BUY when the "
            "symbol's next scheduled earnings date (earnings_events table, FMP) is "
            "0..this many US/Eastern calendar days away -- the same window test as "
            "the Agentic preflight. Fails closed: if the earnings table can't be "
            "read, no new BUYs that cycle; a symbol with no stored earnings rows, "
            "or rows fetched more than 72 h ago, is withheld "
            "(earnings_date_unavailable). A fresh fetch with no upcoming date (ETFs) "
            "is allowed. Needs FMP_EARNINGS_ENABLED (otherwise the table goes stale "
            "and every BUY is withheld). Exits always run. Not validated by any "
            "replay; measured forward on the paper ledger. Default 0 (off) since "
            "2026-11-25, operator: no entry caps; S3 amendment 8 (was 5). Never applies to "
            "the Robinhood queue."
        ),
    )
    PAPER_PIPELINE_MAX_RUNUP_20D: float = Field(
        default=0.0,
        ge=0.0,
        le=2.0,
        allow_inf_nan=False,
        description=(
            "Paper ledger only, main_pipeline only: withhold a new BUY when the "
            "dashboard's 20-day run-up ROC_20 (Close[t-1] / Close[t-21] - 1) is "
            "above this fraction (0.10 = +10%); a value equal to it passes. A "
            "missing, NaN, non-numeric or infinite ROC_20 withholds the BUY "
            "(runup_20d_unavailable), never read as 0. Exits always run. 0 = off, "
            "the default since 2026-11-25 (operator: no entry caps; S3 arm C measures "
            "0.10, the replay's convention). Never applies to the Robinhood queue."
        ),
    )
    PAPER_PIPELINE_REGIME_VETO_ENABLED: bool = Field(
        default=False,
        description=(
            "Paper ledger only, main_pipeline only: withhold a new automated paper BUY "
            "whenever the regime vetoes would block it (the macro kill switch, HMM "
            "risk-off above HMM_RISK_OFF_BLOCK_THRESHOLD, or no HMM reading), even in "
            "HMM_REGIME_GATE_MODE='size_down' and with PAPER_PIPELINE_SKIP_REGIME_GATES "
            "on. This is the rule rule-study S3's arm F measures; off (default) is the "
            "live control (size-down governs, vetoes skipped on paper). Exits always "
            "run. Never applies to the Robinhood queue or the advisory path."
        ),
    )
    PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        allow_inf_nan=False,
        description=(
            "Paper ledger only, main_pipeline only: the smallest regime sizing "
            "multiplier a new automated paper BUY gets in HMM_REGIME_GATE_MODE="
            "'size_down' (max(this floor, HMM risk-on probability); 1.0 = no regime "
            "sizing). None (default) uses HMM_BEAR_MIN_SIZE_MULTIPLIER, i.e. no change. "
            "It exists so a rule study can adopt a regime level for paper trading "
            "without touching HMM_BEAR_MIN_SIZE_MULTIPLIER, which also sizes the "
            "advisory path and the Robinhood queue. A missing HMM reading still sizes "
            "the entry at 0. Never applies to the Robinhood queue."
        ),
    )
    ENTRY_DECISION_LOG_ENABLED: bool = Field(
        default=True,
        description=(
            "Measurement only, never changes an order: record every main_pipeline "
            "paper BUY candidate each cycle, taken or skipped with its reason "
            "(run-up cap, entry caps, earnings blackout, cooldown, probe withheld, "
            "zero Kelly, unsizable, sleeve cash, risk gate, broker reject), in the "
            "entry_decisions table (data/entry_decision_store.py). "
            "scripts/fill_entry_decision_outcomes.py later fills 5/10/20-session "
            "forward returns so skipped and taken names can be compared "
            "(docs/experiments/). Synthetic and abandoned cycles write nothing. "
            "Default on (2026-11-23)."
        ),
    )
    RISK_GATE_VALIDATION_OWNER_ENABLED: bool = Field(
        default=False,
        description=(
            "Paper ledger only, main_pipeline only: feed the pre-trade risk gate's "
            "minimum_validation check with the paper-rules validation of the LIVE "
            "configuration (execution/validation_owner.py): the live paper-rules settings "
            "are matched to a pre-registered replay variant, and a new BUY is withheld "
            "unless reports/paper_rules_family_validation_summary.json is deployable, at "
            "most 30 days old, and that variant's own family-deflated DSR, Sharpe and "
            "max drawdown clear the gate. A missing, stale or unreadable report, or a "
            "config that matches no variant, withholds BUYs (fail closed). Exits always "
            "run. Resolved once per cycle. False (default) = today's behavior (the check "
            "receives no data and passes every order). Never applies to the Robinhood queue. "
            "Ships off as an operator-approved exception to features-ship-on (2026-11-21): the "
            "live defaults since #1249 match no replayed variant, so on it would withhold every BUY."
        ),
    )
    PAPER_CORPORATE_ACTIONS_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper ledger only: once per ET session, before any paper mark or order, apply FMP "
            "stock splits (qty x ratio, avg / ratio) and cash dividends (long credited, short "
            "debited, paid on FMP's pay date) to open paper positions held across the ex-date, "
            "exactly once per symbol/ex-date (paper_corporate_actions). FMP unavailable = nothing "
            "applied, retried next cycle. Never touches the Robinhood account. Off = raw marks only "
            "(a split reads as a loss, dividends are never credited). "
            "docs/known_issues/paper_corporate_actions_2026_11.md"
        ),
    )
    PAPER_CA_SPLIT_CALENDAR_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper-LAB ledger only (main and sleeves are unchanged): a lab symbol whose split "
            "check is missing today skips its per-symbol FMP /splits call when today's "
            "/splits-calendar (already fetched once per ET day) is known, the symbol was fully "
            "checked within the calendar window with an anchor no later than today's, the "
            "calendar lists no unapplied split for it, and it is not its weekly full-check day. "
            "A split is never applied from a calendar row; anything unknown means the per-symbol "
            "call as before. Off = every lab symbol is fetched once per session as before. "
            "docs/known_issues/paper_corporate_actions_2026_11.md"
        ),
    )
    PAPER_CA_DIVIDEND_CALENDAR_ENABLED: bool = Field(
        default=True,
        description=(
            "Paper-LAB ledger only (main and sleeves are unchanged): a lab symbol whose dividend "
            "check is missing today skips its per-symbol FMP /dividends call when today's "
            "/dividends-calendar (fetched once per ET day) is known, the symbol was fully checked "
            "within the last 7 days with an anchor no later than today's, the calendar lists no "
            "unbooked ex-date for it and it is not its weekly full-check day. A dividend is never "
            "booked from a calendar row (amounts and pay dates come from /dividends only); anything "
            "unknown means the per-symbol call as before. A dividend the calendar misses is booked "
            "on the symbol's weekly full check, up to 5 sessions late. Off = every lab symbol is "
            "fetched once per session as before. "
            "docs/known_issues/paper_corporate_actions_dividend_calls_2026_12.md"
        ),
    )
    PAPER_FILL_MAX_QUOTE_AGE_SECONDS: float = Field(
        default=900.0,
        ge=0.0,
        description=(
            "FMPPaperBroker rejects a fill whose FMP quote timestamp is older than "
            "this (or missing), so holiday/early-close/halt cycles never fill at a "
            "stale last price. 0 disables the check. Paper ledger only."
        ),
    )
    # Extended-hours paper trading (2026-11-25, .claude/paper_extended_hours_implementation_plan.md).
    PAPER_EXT_MAX_SPREAD_BPS: float = Field(
        default=75.0,
        gt=0.0,
        description=(
            "Extended-hours paper fills: a symbol whose aftermarket bid/ask spread (over the mid) "
            "is wider than this many basis points is skipped (ext_spread_too_wide), never filled. "
            "Measured 2026-11-25 08:47 ET: median 88 bps; 31 of 68 held/watchlist names within 75."
        ),
    )
    PAPER_EXT_EXIT_MAX_SPREAD_BPS: float = Field(
        default=300.0,
        gt=0.0,
        description=(
            "Extended-hours paper exits only (an order that reduces a held position: signal "
            "exits, RISK REDUCE, ATR stops, sleeve closes): the widest bid/ask spread (bps over "
            "the mid) an exit may still fill against. Entries keep PAPER_EXT_MAX_SPREAD_BPS; an "
            "effective exit cap is never below it. The fill stays at the real bid (the spread is "
            "paid, not hidden), and the quote-age limit is unchanged. Measured 2026-11-25 17:31 "
            "ET: held names FIX 87, VLO 108, DINO 227, SHEL 278 bps were fresh but blocked at 75."
        ),
    )
    PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS: float = Field(
        default=7200.0,
        gt=0.0,
        description=(
            "Extended-hours ATR stops only: whether a stop has TRIGGERED may be judged on an "
            "aftermarket bid up to this old (it must still be printed in the current session). "
            "Detection only: the stop is sent only with a fill-usable bid taken right before "
            "submission (PAPER_EXT_MAX_QUOTE_AGE_SECONDS, PAPER_EXT_EXIT_MAX_SPREAD_BPS); "
            "otherwise it is logged as triggered-not-sent and re-checked next cycle. Thin names' "
            "after-hours quotes often stand unchanged for 20-50 min (measured 2026-11-25)."
        ),
    )
    PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED: bool = Field(
        default=True,
        description=(
            "Extended-hours paper ATR stops only (operator 2026-11-25: \"Allow old-quote exits\"): "
            "a TRIGGERED stop with no fill-usable quote at submission (a stop judged on its stop-check "
            "bid first gets one forced refresh) may fill "
            "against the current session's standing quote up to PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS "
            "old (spread still within PAPER_EXT_EXIT_MAX_SPREAD_BPS, printed this session, the bid "
            "still at or below the stop), at that bid. Thin after-hours names' quotes stand "
            "unchanged for 20-50 min; without this their stops wait for a fresh print or the open. "
            "The fill may exceed the displayed bid size (recorded as qty_over_touch_size). Paper "
            "only; entries and signal exits keep the 300 s age limit."
        ),
    )
    PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS: float = Field(
        default=500.0,
        gt=0.0,
        description=(
            "Extended-hours ATR stops only: the widest bid/ask spread (bps over the mid) whose "
            "bid may decide that a stop has triggered (a wider quote's bid is a stub, not a "
            "price). Detection only, like PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS."
        ),
    )
    PAPER_EXT_MAX_QUOTE_AGE_SECONDS: float = Field(
        default=300.0,
        gt=0.0,
        description=(
            "Extended-hours paper fills only: an aftermarket bid/ask older than this many seconds "
            "(re-checked at every use, not only at fetch) is skipped (ext_stale_quote), never "
            "filled. Cannot be disabled. Phase 0 (2026-11-25) median quote age: 94 s. The regular "
            "session keeps PAPER_FILL_MAX_QUOTE_AGE_SECONDS."
        ),
    )
    PAPER_EXT_LIMIT_BUFFER_BPS: float = Field(
        default=10.0,
        ge=0.0,
        le=500.0,
        description=(
            "Extended-hours paper orders are LIMIT orders: BUY limit = ask x (1 + buffer), SELL "
            "limit = bid x (1 - buffer). The fill is at the bid/ask, bounded by the limit."
        ),
    )
    PAPER_EXT_EXIT_LIMIT_BUFFER_BPS: float = Field(
        default=50.0,
        ge=0.0,
        le=500.0,
        description=(
            "Extended-hours paper exits (risk-reducing SELLs: signal exits, RISK REDUCE, ATR "
            "stops, sleeve closes) use a wider buffer: limit = bid x (1 - buffer), taken from a "
            "fresh bid right before submission, so a falling pre-market gap still fills at the "
            "bid instead of being rejected as not marketable every cycle. Paper only; the fill "
            "stays at the bid, bounded by the limit."
        ),
    )
    PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS: float = Field(
        default=240.0,
        gt=0.0,
        description=(
            "Extended-hours paper trading: one wall-clock budget, in seconds, for ALL of a "
            "cycle's bounded aftermarket-quote prefetches (main pipeline, sleeves, shadow ledger), "
            "measured from when the cycle's shared quote book is built. Each prefetch is capped at "
            "min(its own per-consumer cap, what is left of this budget); once spent, later "
            "consumers fetch nothing and read the memo (ext_prefetch_deadline). Fresh-exit "
            "fetches are not bounded by it. Paper only."
        ),
    )
    # 2026-11-16: FMP's /quote for ET (Energy Transfer) froze at 2026-10-16
    # while yfinance kept trading it, so every hourly RISK REDUCE close of
    # the open ET paper position was rejected as a ~31-day-old quote.
    # Opt-in (default-value policy: execution behavior).
    PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED: bool = Field(
        default=False,
        description=(
            "When FMPPaperBroker's FMP quote is older than PAPER_FILL_MAX_QUOTE_AGE_SECONDS "
            "(or has no timestamp), try yfinance's latest 1-minute bar and fill at its close "
            "only if that bar's own timestamp is within the same age limit; otherwise reject "
            "as before. Applies only to position-reducing orders (closing a held long or "
            "covering a held short for the same strategy); entries and adds, which were "
            "sized on the stale price, keep the rejection. Default False = always reject a "
            "stale FMP quote. Paper ledger only."
        ),
    )
    # Volume-aware paper fills (2026-11-25, .claude/paper_volume_aware_fills_implementation_plan.md;
    # audit P3/P4). Paper ledger only: the Robinhood queue never reads these.
    PAPER_FILL_MAX_ADV_PARTICIPATION: float = Field(
        default=0.05,
        ge=0.0,
        le=1.0,
        description=(
            "Regular-hours paper fills: the paper account fills at most this fraction of the "
            "symbol's average daily volume (ADV, shares; from daily bars, else the FMP profile) "
            "per ET day, counting every strategy's fills in the symbol that day. An order above "
            "what is left is partially filled up to it (status partially_filled, remainder "
            "cancelled); nothing left rejects it. ADV unknown = no cap (logged reason in the "
            "order's fill_context). 0 disables the cap. Paper ledger only."
        ),
    )
    PAPER_EXT_MAX_ADV_PARTICIPATION: float = Field(
        default=0.005,
        ge=0.0,
        le=1.0,
        description=(
            "Extended-hours (pre/post) paper fills: at most this fraction of ADV per ET day "
            "(minus the symbol's fills already today); the excess "
            "is cancelled (partial fill). The displayed touch size is reported in the order's "
            "fill_context (qty_over_touch_size) but not enforced, because FMP does not document "
            "whether aftermarket sizes are shares or round lots. 0 disables the cap. "
            "Paper ledger only."
        ),
    )
    PAPER_FILL_MARKET_IMPACT_ENABLED: bool = Field(
        default=True,
        description=(
            "Regular-hours paper fills add a square-root market-impact cost, "
            "1.0 x daily volatility x sqrt(order shares / ADV) of the trade value "
            "(execution/cost_model.py::TieredCostModel.IMPACT_Y, literature value). Unknown "
            "ADV or volatility = no impact term, with the reason logged. Also: an unknown "
            "market cap is looked up in the FMP profile and, if still unknown, priced at the "
            "mid_cap tier instead of large_cap. False = the pre-2026-11-25 paper cost (backtest "
            "callers of TieredCostModel are unaffected either way). Paper ledger only."
        ),
    )
    # 2026-11-25 (branch paper-stale-exit-bid-ask): a thin name's FMP /quote can
    # stay frozen for hours while its bid/ask keeps updating (sell CRAC rejected
    # 8 times on quotes 3.7-5.2 h old, 2026-11-21..25). Paper behavior, so it
    # ships on (default-value policy); this is the kill switch.
    PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED: bool = Field(
        default=True,
        description=(
            "When FMPPaperBroker's FMP quote is stale in regular hours (older than "
            "PAPER_FILL_MAX_QUOTE_AGE_SECONDS or of unknown age), fill the order at the real bid "
            "(SELL) / ask (BUY) of the cycle's shared quote book (FMP /aftermarket-quote), held to "
            "that book's rules (PAPER_EXT_MAX_QUOTE_AGE_SECONDS, PAPER_EXT_MAX_SPREAD_BPS), to "
            "PAPER_FILL_MAX_QUOTE_AGE_SECONDS, and printed since today's 09:30 ET open (a holiday "
            "or unknown calendar: no fill). Exits always qualify; an entry only within 100 bps of "
            "the stale price it was sized on. Tried before the yfinance fallback; otherwise the "
            "order is rejected as before. False = never. Paper ledger only."
        ),
    )
    # 2026-12-01 (branch fmp-outage-yahoo-fills): FMP's data-usage limit was
    # hit on 2026-11-30 and every regular-hours paper order was rejected
    # ("FMP quote failed"). Paper behavior, operator decision: ships on.
    PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED: bool = Field(
        default=True,
        description=(
            "When FMP's /quote is unavailable (HTTP 429, 5xx, a usage-limit body, a transport "
            "error, or an open FMP cooldown; never a bad key, an out-of-plan endpoint or a bad "
            "symbol), FMPPaperBroker prices a REGULAR-hours paper order (and "
            "get_live_quote_price, which sleeves size with) at Yahoo's latest 1-minute trade, "
            "held to PAPER_FILL_MAX_QUOTE_AGE_SECONDS, printed today since the 09:30 ET open, "
            "with FMP_FALLBACK_ENABLED on. Tagged quote_source 'yahoo_fmp_unavailable'. Never in "
            "pre/post sessions (they stay FMP-only). False = reject as before. Paper ledger only."
        ),
    )
    PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE: int = Field(
        default=400,
        ge=0,
        description=(
            "Most Yahoo quote fetches the FMP-outage fallback "
            "(PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED) makes per daemon cycle (per shared "
            "quote book; per broker when there is none). Past it, orders are rejected as before. "
            "Quotes reused within 60 s (sizing then fill) do not count. 0 = no fallback fetches. "
            "Paper ledger only."
        ),
    )
    PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES: list[str] = Field(
        default_factory=lambda: ["Manual Trade", "Delta Hedge", "untagged"],
        description=(
            "Paper-trade strategy_ids never bridged into the transactions_store 'trades' "
            "ledger (case-insensitive). Defaults to the non-signal buckets: discretionary "
            "Quick Trade/order-ticket clicks ('Manual Trade'), SPY delta-hedge legs "
            "('Delta Hedge'), and legacy unattributed inventory ('untagged'). JSON array in .env."
        ),
    )
    MODEL_TRADE_STRATEGIES: list[str] = Field(
        default_factory=lambda: ["main_pipeline"],
        description=(
            "ALLOWLIST of strategy ids whose closed trades count as model outcomes "
            "(execution/model_trade_policy.py): only these are bridged from the paper "
            "ledger into the transactions_store 'trades' ledger, and only these feed "
            "production Kelly sizing, the scoring Edge Ratio and the ML paper_* features. "
            "Case-insensitive; option contracts and EXCLUDED_TRADES never count. A new "
            "strategy id is not evidence until it is named here (2026-11-23 paper-feedback "
            "review: the old denylist bridged any unrecognized id). JSON array in .env."
        ),
    )
    KELLY_SAMPLE_START_DATE: str = Field(
        default="2026-11-17",
        description=(
            "Production Kelly (StrategyEngine aggregate path and the advisory/live-queue "
            "path) estimates p and b only from model trades ENTERED on or after this date "
            "(YYYY-MM-DD, UTC). Default: the 2026-11-17 scoring-parity cutover, so trades "
            "decided by the old scoring model never judge the current one. Empty = no cut. "
            "The cold-start scale-in still counts every model trade (history depth)."
        ),
    )
    PAPER_OPTION_MARK_CACHE_SECONDS: float = Field(
        default=60.0,
        description=(
            "TTL (seconds) of the in-process option-chain cache PaperAccountStore uses to mark "
            "paper option positions from real chain data (bid/ask mid, else Black-Scholes on the "
            "contract's live IV). Bounds chain downloads when marks are read repeatedly."
        ),
    )
    OPTIONS_RISK_FREE_RATE: float = Field(
        default=0.045,
        description="Annualized risk-free interest rate for options pricing and Greeks calculation.",
    )



    LIVE_TRADE_EXECUTION_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for broker_live_execution_mcp.py's execute_live_trade/"
            "confirm_live_trade tool pair — the standalone MCP server that places "
            "orders through the configured broker (the FMP paper ledger only, "
            "since Alpaca was removed 2026-09-30). Defaults False: this changes what the "
            "platform can do with real capital, so it does not follow the "
            "2026-08-03 'new admin capabilities default True' convention (which "
            "explicitly excludes anything changing trading behavior) — it "
            "follows BROKER_BACKEND/AUTOMATION_WRITES_ENABLED's precedent "
            "instead. Must be True, together with LIVE_TRADE_APPROVAL_ENABLED, "
            "before a real order can ever be placed through this path."
        ),
    )
    LIVE_TRADE_APPROVAL_ENABLED: bool = Field(
        default=False,
        description=(
            "Gates POST /pilots/execution/{token}/approve and "
            "/pilots/execution/{token}/reject on the Pilots API — the ONLY way "
            "a live-trade proposal's status can become 'approved', and "
            "therefore the only path that lets confirm_live_trade actually "
            "submit an order. Defaults False, the same real-capital carve-out "
            "as LIVE_TRADE_EXECUTION_ENABLED."
        ),
    )
    STATE_API_TOKEN: Optional[str] = Field(
        default=None,
        description=(
            "Bearer token for the read-only State API (api/state_api.py). "
            "SECRET — never GUI-writable, never logged. When unset, the API's "
            "data endpoints are unauthenticated (fail-open for local use)."
        ),
    )
    ORCHESTRATOR_DAEMON_TOKEN: Optional[str] = Field(
        default=None,
        description=(
            "Bearer token guarding POST /run on the orchestrator Control API "
            "(api/control_api.py). SECRET — never GUI-writable, never logged. "
            "Unlike STATE_API_TOKEN, this is FAIL-CLOSED: when unset, the "
            "command endpoint is disabled entirely (403) rather than open — "
            "triggering a real pipeline run is a materially different risk "
            "than reading already-persisted state."
        ),
    )
    ORCHESTRATOR_API_PORT: int = Field(
        default=8601,
        description=(
            "TCP port the orchestrator Control API (api/control_api.py) binds "
            "to when hosted inside the orchestrator daemon process "
            "(desktop/orchestrator_daemon.py). Bound to 127.0.0.1 only."
        ),
    )
    FOLLOW_API_TOKEN: Optional[str] = Field(
        default=None,
        description=(
            "Bearer token guarding the follow WRITE-path on the Pilots API "
            "(api/pilots_api.py — PUT /follows, POST /pilots/{id}/follow). "
            "SECRET — never GUI-writable, never logged. Like "
            "ORCHESTRATOR_DAEMON_TOKEN and unlike STATE_API_TOKEN, this is "
            "FAIL-CLOSED: when unset, the follow endpoints are disabled "
            "entirely (403) rather than open — persisting a follow that "
            "produces a gated order queue is a materially different risk than "
            "reading already-persisted Pilot state. Read endpoints on the same "
            "API use the fail-open STATE_API_TOKEN instead."
        ),
    )
    MCP_HTTP_BEARER_TOKEN: Optional[str] = Field(
        default=None,
        description=(
            "Bearer token gating the entire streamable-http MCP transport "
            "(investyo_mcp_server.py --transport streamable-http). SECRET — "
            "never GUI-writable, never logged. FAIL-CLOSED: the server refuses "
            "to start in that transport mode without it — this transport is "
            "meant for a tunneled/remote MCP Apps SDK connector, a materially "
            "different exposure than the default local stdio transport. "
            "Single-purpose — must never be reused for FOLLOW_API_TOKEN, "
            "ORCHESTRATOR_DAEMON_TOKEN, or any other write surface's token."
        ),
    )
    MCP_OAUTH_ENABLED: bool = Field(
        default=False,
        description=(
            "Switches investyo_mcp_server.py --transport streamable-http from "
            "static bearer-token auth (MCP_HTTP_BEARER_TOKEN) to a full OAuth "
            "2.1 authorization server (mcp_oauth_provider.py), so claude.ai's "
            "custom-connector UI — which has no static-bearer-token field — "
            "can connect. RFC 7591 dynamic client registration is "
            "unauthenticated by design, so this flag alone does not gate "
            "access: MCP_OAUTH_PASSWORD, checked at the /login form, is the "
            "real trust boundary once a client can register itself and start "
            "an auth flow. False (default) preserves today's exact bearer-only "
            "behavior — mcp_oauth_provider.py is never imported. Carries no "
            "secret material, so per the 2026-08-08 operator decision (see "
            "shared/env_io.py's ALLOWED_KEYS) it is GUI-writable; it decides "
            "which authorization-server endpoints (/register, /authorize, "
            "/token, /revoke) are live on the streamable-http transport, a "
            "bigger risk than an ordinary GUI-writable tunable, so it is also "
            "a settings_keysets.DANGEROUS_KEYS member requiring typed "
            "confirmation on write regardless of which editor is used."
        ),
    )
    MCP_OAUTH_ISSUER_URL: Optional[str] = Field(
        default=None,
        description=(
            "The externally-reachable base URL (scheme + host, no path) that "
            "investyo_mcp_server.py advertises as its OAuth issuer when "
            "MCP_OAUTH_ENABLED is True — must match the stable/named tunnel "
            "hostname the server is actually reached through, since OAuth has "
            "an issuer-identity concept the plain bearer-token transport "
            "doesn't. Not a secret — it's a public hostname, the same value "
            "an operator would put in a browser address bar. Required "
            "(construction fails) when MCP_OAUTH_ENABLED is True."
        ),
    )
    MCP_OAUTH_PASSWORD: Optional[str] = Field(
        default=None,
        description=(
            "Passphrase gating the OAuth /login form (investyo_mcp_server.py "
            "--auth-mode oauth, MCP_OAUTH_ENABLED=True). SECRET — never "
            "GUI-writable, never logged. This is the actual trust boundary "
            "for the OAuth authorization flow, since dynamic client "
            "registration (RFC 7591) itself is unauthenticated by design. "
            "Required (fails closed) when MCP_OAUTH_ENABLED is True — an "
            "empty/unset password is never treated as 'anything passes'."
        ),
    )
    MCP_OAUTH_MULTI_USER_ENABLED: bool = Field(
        default=False,
        description=(
            "Switches the OAuth /login form from the single-passphrase check "
            "(MCP_OAUTH_PASSWORD) to per-user credentials in oauth_users "
            "(mcp_oauth_store.py), provisioned via scripts/manage_oauth_users.py. "
            "False (default) preserves today's exact single-password behavior. "
            "GUI-writable (non-secret) but a settings_keysets.DANGEROUS_KEYS "
            "member -- flipping it changes the entire auth trust boundary, the "
            "same risk class MCP_OAUTH_ENABLED itself already carries."
        ),
    )
    PILOTS_API_ENABLED: bool = Field(
        default=True,
        description=(
            "Host the Pilots API (api/pilots_api.py) inside the persistent "
            "orchestrator daemon process (desktop/orchestrator_daemon.py) on "
            "PILOTS_API_PORT, alongside the existing Control API. False "
            "(default) preserves today's exact behavior — pilots_api.py "
            "remains a manually-launched standalone `uvicorn` service, "
            "unaffected by the daemon's lifecycle. Only takes effect when the "
            "daemon entrypoint itself is run (this flag controls what the "
            "daemon PROCESS hosts once launched)."
        ),
    )
    PILOTS_API_PORT: int = Field(
        default=8602,
        description=(
            "TCP port the Pilots API (api/pilots_api.py) binds to when hosted "
            "inside the orchestrator daemon process (PILOTS_API_ENABLED=True). "
            "Bound to 127.0.0.1 only. Matches the port used in the documented "
            "standalone launch command (`uvicorn api.pilots_api:app --port 8602`)."
        ),
    )
    JOBS_API_ENABLED: bool = Field(
        default=True,
        description=(
            "Enable background process execution and SSE log streaming endpoints "
            "on the orchestrator Control API (api/control_api.py). False (default) "
            "preserves fail-closed behavior for jobs execution."
        ),
    )
    COMMAND_EXECUTION_ENABLED: bool = Field(
        default=False,
        description=(
            "Enable the 'command' job type on the orchestrator Control API's "
            "POST /jobs (api/_jobs.py) — lets the webapp's Commands screen "
            "actually run a manifest-listed CLI target (not just compose/copy "
            "it), gated on top of the existing JOBS_API_ENABLED + "
            "ORCHESTRATOR_DAEMON_TOKEN guard already protecting POST /jobs. "
            "False (default) preserves today's compose-only behavior. Carries "
            "no secret material, so per the 2026-08-08 operator decision (see "
            "shared/env_io.py's ALLOWED_KEYS) it is GUI-writable; it gates "
            "execution of the global kill switch, a forced Robinhood re-login, "
            "and arbitrary flags to the orchestrators, a materially bigger "
            "risk than the fixed 7-job-type dispatch JOBS_API_ENABLED alone "
            "already covers, so it is also a settings_keysets.DANGEROUS_KEYS "
            "member requiring typed confirmation on write regardless of which "
            "editor is used."
        ),
    )

    # --- Market-data layer (data/market_data.py) ---
    # Explicit provider override.  When absent the platform auto-selects
    # yfinance (zero config, ~15-min delayed).
    # NOTE: FMP is deliberately NOT part of that auto-select ladder — see the
    # description below and section 25.
    MARKET_DATA_PROVIDER: Optional[str] = Field(
        default="fmp",
        description=(
            "Force a specific market-data backend: 'fmp' or "
            "'yfinance'. Defaults to 'fmp' by explicit operator decision. "
            "When set to 'fmp', quotes and bars are routed to FMP if "
            "FMP_QUOTES_ENABLED / FMP_BARS_ENABLED are True (the two-gate convention). "
            "Note: operator accepted risk of switching primary price provider to FMP "
            "before full live eyeball verification against market open."
        ),
    )
    # --- Jules coding-agent API (data/jules_client.py) --------------------
    # Google's Jules (https://jules.googleapis.com) — an external, autonomous
    # coding agent that can be pointed at a connected GitHub repo and, in
    # AUTO_CREATE_PR mode, opens a real unsupervised PR when it finishes. See
    # docs/JULES_INTEGRATION.md for the full setup/safety writeup.
    JULES_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Jules coding-agent API key (https://jules.google.com — see "
            "docs/JULES_INTEGRATION.md). SECRET — masked in the GUI, never "
            "GUI-writable (CONSTRAINT #3). When absent, data/jules_client.py "
            "short-circuits every request with zero network cost and both "
            "list_jules_sources/dispatch_jules_task degrade to a clear "
            "'not configured' message — no crash. Setting it alone changes "
            "NOTHING: JULES_ENABLED must also be explicitly turned on."
        ),
    )
    JULES_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the Jules coding-agent integration "
            "(data/jules_client.py, investyo_mcp_server.py's "
            "list_jules_sources/dispatch_jules_task tools, "
            "scripts/jules_dispatch.py). Default False and deliberately NOT "
            "covered by the 2026-08-07 'new admin/write capabilities default "
            "True' policy: that policy applies to internal Stockpy "
            "capabilities gated behind this platform's own command tokens; "
            "Jules is a third-party autonomous agent that opens real PRs on "
            "the operator's actual GitHub repo, with no internal trust "
            "boundary standing between 'flag on' and 'PR created' beyond "
            "each dispatch call's own confirm=True argument. This field is "
            "also a settings_keysets.DANGEROUS_KEYS member — flipping it "
            "requires typed confirmation through any settings editor that "
            "exposes it, on top of the per-call confirm gate."
        ),
    )
    JULES_REQUEST_TIMEOUT_SECONDS: int = Field(
        default=30,
        description=(
            "HTTP timeout (seconds) for every data/jules_client.py request "
            "(list_sources, dispatch_session)."
        ),
    )
    JULES_APPROVAL_TTL_SECONDS: int = Field(
        default=600,
        description=(
            "TTL (seconds) for a pending Jules dispatch approval recorded "
            "by data/jules_client.py's request_dispatch_approval() (Phase 1 "
            "of the 2026-09 confirm=True hardening pass -- see "
            "docs/JULES_INTEGRATION.md Sec 4). An approval_token not "
            "consumed by dispatch_session() within this window expires and "
            "can no longer authorize a dispatch; a fresh "
            "request_dispatch_approval() call is required. Default 600s "
            "(10 minutes)."
        ),
    )
    JULES_DISPATCH_COOLDOWN_SECONDS: float = Field(
        default=60.0,
        description=(
            "Minimum seconds required between two successful "
            "data/jules_client.py dispatch_session() calls (Phase 2 of the "
            "2026-09 confirm=True hardening pass -- see "
            "docs/JULES_INTEGRATION.md Sec 4), enforced by reading the last "
            "recorded timestamp in the dispatch ledger "
            "(output/jules_dispatched.jsonl) -- no separate rate-limiter "
            "state. Protects against an accidental rapid/looping dispatch "
            "(e.g. a misbehaving automation retrying in a tight loop), NOT "
            "against a single deliberate dispatch. Set to 0 to disable."
        ),
    )
    # TTL (seconds) for the in-process quote cache in CompositeProvider.
    # Prevents redundant network calls within a single refresh cycle.
    # Quotes must NOT be persisted to disk — cache is in-process only.
    MARKET_DATA_QUOTE_TTL_SECONDS: int = Field(
        default=30,
        description="In-process quote cache TTL in seconds (never persisted to disk).",
    )
    CYCLE_QUOTE_REUSE_SECONDS: float = Field(
        default=480.0,
        ge=0.0,
        le=3600.0,
        description=(
            "Ships on (operator, 2026-12-04). Inside a daemon/orchestrator cycle, a quote "
            "fetch (paper position marking, the advisory step's live quote, the data "
            "engine) may reuse a usable FMP /quote answer up to this many seconds old, "
            "fetched by any caller, instead of a new request: the cycle asked FMP for the "
            "same symbols 5-7 minutes apart. Outside a cycle (Pilots screens, live tick "
            "stream, Quick Trade, MCP tools, the live-execution risk check) quotes keep "
            "the MARKET_DATA_QUOTE_TTL_SECONDS cache. Paper fills never reuse (they fetch "
            "their own quote). 0 turns reuse off."
        ),
    )
    FUNDAMENTALS_QUOTE_REUSE_SECONDS: float = Field(
        default=3900.0,
        ge=0.0,
        le=86400.0,
        description=(
            "Ships on (operator, 2026-12-04). How old a usable FMP /quote answer the "
            "fundamentals refresh may reuse (any caller's, e.g. last cycle's marking or "
            "advisory quote) to stamp price ratios (P/E, P/B, dividend yield) and refresh "
            "a cached market cap. Never below MARKET_DATA_QUOTE_TTL_SECONDS. 0 means the "
            "quote cache TTL only."
        ),
    )
    MARKET_DATA_BARS_TTL_SECONDS: int = Field(
        default=900,
        description=(
            "In-process OHLCV intraday-bars cache TTL in seconds (never persisted "
            "to disk). Bars are daily-resolution, so a few-minutes TTL collapses "
            "the repeated per-symbol history fetches (universe pre-fetch + advisory "
            "refetch + GUI panels) into a single network pull within the window. "
            "Defaults to 15 min to align with DATA_FRESHNESS_TTL_SECONDS (the "
            "cross-cycle persisted-freshness gate); this is the in-process, "
            "single-cycle companion to that gate."
        ),
    )
    # Read-only bar frames the API processes (metrics_api, data_api, the
    # retrospective composer) fetch through HistoricalStore(readonly=True),
    # which live-tops-up on every call once a session has elapsed but never
    # writes. shared/api_bar_cache.py keeps each (symbol, lookback, ET date)
    # frame for this long. 0 disables the cache.
    API_BAR_CACHE_TTL_SECONDS: int = Field(
        default=900,
        ge=0,
        description=(
            "TTL in seconds of the API processes' in-memory read-only bar cache "
            "(shared/api_bar_cache.py), keyed by symbol, lookback and ET date; "
            "empty, failed and stale frames are never cached. 0 disables it."
        ),
    )
    MARKET_DATA_LATENCY_TRACKING_ENABLED: bool = Field(
        default=False,
        description=(
            "Automatic, in-process instrumentation (market_data_latency.py) of "
            "CompositeProvider.get_latest_quote's real (non-cache-hit) fetch "
            "path -- records the gap between a provider's own quote timestamp "
            "and local ingestion time to an in-memory ring buffer (never "
            "persisted to disk; clears on process restart), feeding Mission "
            "Control's per-symbol data-latency heatmap "
            "(pilots/observability.py::latency_heatmap_summary). False (the "
            "default) is a complete no-op -- zero recording, zero overhead on "
            "the quote-fetch hot path -- matching this codebase's convention "
            "that new diagnostic instrumentation defaults off even when "
            "read-only (e.g. SECTOR_HEAT_ENABLED)."
        ),
    )
    BROWSER_DIAGNOSTICS_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables genuine Chromium-based headless captures (browser_diagnostics.py) "
            "for MCP webapp introspection tools (inspect_webapp_screen, audit_webapp_vitals, "
            "compare_screen_snapshots). Requires a separate `playwright install chromium` "
            "step by the operator. Default True since 2026-11-21 (operator: features ship on). When False or when playwright is missing, "
            "those tools degrade cleanly to their existing HTTP-only or mocked fallbacks."
        ),
    )
    BROWSER_DIAGNOSTICS_TIMEOUT_SECONDS: float = Field(
        default=15.0,
        description=(
            "Maximum wall-clock time allowed for a headless Chromium capture before it "
            "is dead-lettered and degraded to the fallback path. Protects the API "
            "event loop from hanging on a stalled DOM."
        ),
    )
    EDGE_RATIO_SCORING_MIN_TRADES: int = Field(
        default=10,
        ge=1,
        description=(
            "Minimum number of a symbol's past closed MODEL trades "
            "(transactions_store `trades` rows passing "
            "execution.model_trade_policy.filter_model_trades, each with a "
            "measurable MFE/MAE) before its realized Edge Ratio (mean MFE / "
            "mean MAE, shrunk toward 1.0 by EDGE_RATIO_SCORING_PRIOR_TRADES) is "
            "scored by signals/edge_garch.py on both the paper pipeline and the "
            "advisory/live-queue path. Fewer trades = NaN (edge_garch scores "
            "nothing for it). Trades whose entry predates the first bar, "
            "one-session holds on daily bars, and daily-bar entries outside the "
            "entry session's range (EDGE_RATIO_SCALE_TOLERANCE) are "
            "unmeasurable and do not count. Default 10 since 2026-11-23 (was 3; "
            "operator-approved). See evaluation_engine.scoring_edge_ratios."
        ),
    )
    EDGE_RATIO_SCORING_LOOKBACK_TRADES: int = Field(
        default=20,
        ge=1,
        description=(
            "How many of a symbol's most recent measurable past closed model "
            "trades the scored Edge Ratio averages over "
            "(evaluation_engine.scoring_edge_ratios). Raised to "
            "EDGE_RATIO_SCORING_MIN_TRADES when set below it."
        ),
    )
    EDGE_RATIO_SCORING_PRIOR_TRADES: int = Field(
        default=10,
        ge=0,
        description=(
            "Sample-size shrinkage of the scored Edge Ratio toward neutral 1.0 "
            "before signals/edge_garch.py thresholds it (+15 at >= 1.2, -15 "
            "below 0.8): r_shrunk = (n * r + k * 1.0) / (n + k), with n the "
            "number of measurable trades used and k this value (a pseudo-count "
            "of neutral trades). 0 = no shrinkage. Applied inside "
            "evaluation_engine.scoring_edge_ratios, so both scoring paths get it."
        ),
    )
    EDGE_RATIO_SCALE_TOLERANCE: float = Field(
        default=0.02,
        ge=0.0,
        description=(
            "Scale check for the scored Edge Ratio on daily bars "
            "(evaluation_engine.scoring_edge_ratios): bars are split/dividend "
            "adjusted in place by the vendor while a trade's entry_price is the "
            "raw fill, so a trade whose entry price lies outside the entry "
            "session's [Low, High] widened by this relative tolerance "
            "(Low * (1 - tol) .. High * (1 + tol)) is skipped as unmeasurable. "
            "Catches splits and large re-adjustments; a small dividend "
            "re-adjustment inside the tolerance is NOT detected."
        ),
    )
    EXCURSION_INTRADAY_ENABLED: bool = Field(
        default=False,
        description=(
            "Opt-in (Phase-1 audit item B2): evaluation_engine.calculate_edge_ratio "
            "consumes hourly bars (MarketDataProvider.get_intraday_bars(..., "
            "interval='1h')) over the trade hold window instead of daily bars, "
            "for finer Maximum Favorable/Adverse Excursion (MFE/MAE) resolution "
            "on same-day or short holds. Daily bars are already genuine (not "
            "fabricated) and adequate for multi-day holds; this only adds "
            "intraday precision. Any hourly-fetch failure (provider error, "
            "unsupported interval, empty result) degrades to the existing "
            "daily-bar path rather than raising -- never blocks the excursion "
            "calculation. False (the default) reproduces pre-existing "
            "daily-only behavior exactly -- matches the FORECAST_USE_GARCH_SIGMA "
            "opt-in convention."
        ),
    )
    # Cross-cycle data-freshness gate (persisted marker, see main_orchestrator.
    # _data_is_fresh / _mark_data_refreshed). When an INTERVAL-triggered daemon
    # cycle finds the last successful data pull was younger than this TTL, it
    # SKIPS the network refresh entirely rather than re-pulling every 5 min.
    # Manual "Run Pipeline" / --refresh / any non-interval trigger always
    # bypasses the gate (force=True). 0 disables the gate (every cycle pulls,
    # the pre-gate behavior). Unlike MARKET_DATA_BARS_TTL_SECONDS (in-process,
    # dies with the process), this survives daemon restarts via a small marker
    # file in OUTPUT_DIR, so a fresh daemon does not immediately re-pull.
    DATA_FRESHNESS_TTL_SECONDS: int = Field(
        default=900,
        description=(
            "Skip an interval-triggered daemon refresh when the last successful "
            "data pull was younger than this many seconds (default 15 min). "
            "Manual/forced runs always bypass. 0 disables the gate."
        ),
    )
    # TTL (seconds) for the in-process fundamentals cache in CompositeProvider.
    # Fundamentals are quarterly/slow-moving, so a multi-hour TTL is safe and
    # prevents repeated orchestrator passes from exhausting vendor rate limits.
    # Both positive AND empty responses are cached so rate-limited symbols
    # don't re-trigger network calls within the window.
    FUNDAMENTALS_CACHE_TTL_SECONDS: int = Field(
        default=21_600,
        description="In-process fundamentals cache TTL in seconds (default 6 h).",
    )
    # Shorter TTL specifically for NEGATIVE (empty-dict) fundamentals responses
    # -- a provider that was rate-limited or briefly down would otherwise stay
    # "no data" for the full positive-cache TTL (up to 6 h) even after it
    # recovers. Negative results are re-tried much sooner than positive ones.
    FUNDAMENTALS_NEG_CACHE_TTL_SECONDS: int = Field(
        default=900,
        description="In-process NEGATIVE (empty) fundamentals cache TTL in seconds (default 15 min).",
    )
    # TTL for the slow-moving FMP fundamentals endpoints (/profile,
    # /dividends, TTM ratios), cached separately (memory + disk) by
    # data/market_data.py::FMPProvider so a quote/TTM refresh does not refetch
    # them. Each symbol's TTL gets the same deterministic -50%..0 jitter as
    # FUNDAMENTALS_CACHE_TTL_SECONDS. 0 disables the static cache.
    # Default 3 days (operator, 2026-12-03; was 24 h): a 24 h TTL expired over
    # every overnight gap, so the day's first cycle refetched all three
    # endpoints for every symbol and timed out
    # (docs/known_issues/fundamentals_first_cycle_timeout_2026_12.md). Only
    # filing-driven fields age: a cached profile's price is dropped and its
    # marketCap taken from the fresh quote, a cached ratios-ttm payload's
    # P/E, P/B and yield are rescaled to the fresh quote (or dropped).
    FUNDAMENTALS_STATIC_TTL_SECONDS: int = Field(
        default=259_200,
        ge=0,
        description=(
            "Cache TTL in seconds for the slow-moving FMP fundamentals endpoints "
            "(profile, key-metrics-ttm, ratios-ttm; cached ratios-ttm price "
            "ratios follow the fresh quote; dividends use FMP_DIVIDENDS_STATIC_TTL_SECONDS); "
            "default 3 days. 0 disables the static cache (memory and disk) for all of them, "
            "dividends included: every call fetches from FMP."
        ),
    )
    # Last-known-good fill for a timed-out fundamentals batch (operator,
    # 2026-12-03): main_orchestrator._salvage_partial fills the symbols that
    # did not finish from the TTL-free disk cache or fundamentals_history,
    # at most this many ET calendar days old, price fields removed and
    # price-dependent ratios restamped to the cycle's closes
    # (data/fundamentals_fallback.py). Only with
    # DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT on (the salvage path).
    FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS: int = Field(
        default=4,
        ge=0,
        le=30,
        description=(
            "When a fundamentals batch times out (DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT on), "
            "fill the symbols that did not finish from their last-known-good copy (disk "
            "cache, else fundamentals_history) at most this many ET calendar days old; "
            "price fields removed, P/E, P/B, market cap and dividend yield restamped to "
            "the cycle's close. Coverage for DATA_FETCH_PARTIAL_MIN_COVERAGE counts fresh "
            "plus filled. Default 4; 0 turns the fill off."
        ),
    )
    FMP_DIVIDENDS_STATIC_TTL_SECONDS: int = Field(
        default=604_800,
        ge=0,
        description=(
            "FMP PR 3: cache TTL in seconds for the /dividends history in the "
            "fundamentals static cache (memory + disk); default 7 days, with the "
            "same per-symbol -50%..0 jitter. A dividend series changes at most "
            "quarterly and feeds only the multi-year dividend-growth "
            "fundamentals (data_engine.py::_dividends_for); the paper "
            "corporate-actions step reads ex-dates itself, once per ET day, "
            "outside this cache. 0 disables the cache for dividends only."
        ),
    )
    BETA_LOOKBACK_DAYS: int = Field(
        default=504,
        description=(
            "Trailing calendar days of daily returns used to compute beta in the "
            "Yahoo-derived fundamentals engine (Cov(stock,SPY)/Var(SPY)). ~2 years."
        ),
    )
    FUNDAMENTALS_SOURCE: str = Field(
        default="fmp",
        description=(
            "Primary fundamentals backend: 'fmp' (Financial Modeling Prep, default by "
            "explicit operator decision), 'yahoo' (statement-derived), or 'yfinance_info' "
            "(raw .info fallback). "
            "'fmp' requires FMP_FUNDAMENTALS_ENABLED=true; with either half missing "
            "the Yahoo path is used as fallback when FMP_FALLBACK_ENABLED is True. "
            "Note: operator accepted risk of switching primary fundamentals provider to FMP "
            "before full live eyeball verification."
        ),
    )

    # --- 25. Financial Modeling Prep (data/fmp_client.py) ---
    # One HTTP seam (data/fmp_client.py) shared by every FMP consumer, because
    # the rate limit is per-ACCOUNT: per-concern limiters would blow the budget
    # by construction. Every capability gate below defaults to True by explicit
    # operator decision for the full FMP rollout.
    FMP_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Financial Modeling Prep API key (https://financialmodelingprep.com). "
            "SECRET — masked in the GUI, never GUI-writable (CONSTRAINT #3). "
            "When absent, data/fmp_client.py short-circuits every request with "
            "zero network cost and every FMP-backed feed degrades to its "
            "existing source or to NaN — no crash, no fabricated default. "
            "Setting it alone changes NOTHING: each feed also needs its own "
            "FMP_*_ENABLED gate (and, for quotes/bars/fundamentals, an "
            "explicit MARKET_DATA_PROVIDER / FUNDAMENTALS_SOURCE of 'fmp')."
        ),
    )
    # ── FMP client tuning (throttle / retry / breaker) ───────────────────
    # FMP's Starter tier publishes 300 req/min, but the enforcement semantics
    # (per-key vs. per-IP, burst-tolerant vs. strict) could not be verified
    # from this sandbox — so these are a conservative choice targeting ~240/min
    # (80% of the ceiling), NOT a documented contract. They are settings
    # precisely so an operator can tune them against observed behaviour.
    # FMP_MIN_REQUEST_INTERVAL_SECONDS=0 with FMP_MAX_RETRIES=0 and
    # FMP_COOLDOWN_THRESHOLD=0 reproduces un-throttled behaviour exactly.
    FMP_BASE_URL: str = Field(
        default="https://financialmodelingprep.com/stable",
        description=(
            "Base URL every data/fmp_client.py request is built from "
            "(f'{FMP_BASE_URL}/{path}'). The '/stable' family is the one the "
            "verified endpoint paths belong to; pointing this at the legacy "
            "'/api/v3' family would 404 or return a different response shape."
        ),
    )
    FMP_TIMEOUT_SECONDS: float = Field(
        default=10.0,
        description=(
            "Per-request HTTP timeout (seconds) for data/fmp_client.py. A "
            "timeout is treated as a transport error: never retried (an "
            "immediate retry of a timeout just times out again at full cost) "
            "but it does count toward FMP_COOLDOWN_THRESHOLD."
        ),
    )
    FMP_MIN_REQUEST_INTERVAL_SECONDS: float = Field(
        default=0.25,
        description=(
            "Minimum seconds between FMP request ISSUANCE, shared process-wide "
            "across every FMP consumer (the budget is per-ACCOUNT, so one "
            "limiter is the only correct design). 0.25 s = 240 req/min by "
            "construction, 80% of the published Starter ceiling. Honest cost: "
            "~100 requests/cycle at this spacing is ~25 s of SERIALIZED "
            "issuance — FMP turns N parallel yfinance calls into N serialized "
            "ones, so DATA_FETCH_MAX_CONCURRENCY buys nothing on this path "
            "(FMP_MAX_SECONDS_PER_CYCLE is the guard). 0 disables spacing "
            "entirely; with FMP_MAX_RETRIES=0 and FMP_COOLDOWN_THRESHOLD=0 "
            "that reproduces un-throttled behaviour exactly."
        ),
    )
    FMP_MAX_RETRIES: int = Field(
        default=2,
        description=(
            "Retries after an FMP HTTP 429/5xx before the request is given up "
            "on, with exponential backoff from FMP_RETRY_BACKOFF_SECONDS (a "
            "Retry-After response header, when present and parseable, takes "
            "precedence over the computed wait). Only 429/5xx are retried: a "
            "404 is a bad symbol rather than an overloaded host, a 401 is a "
            "rejected key, and a 403 is a plan entitlement — none of the three "
            "improves by being asked again. 0 disables retrying; with "
            "FMP_MIN_REQUEST_INTERVAL_SECONDS=0 and FMP_COOLDOWN_THRESHOLD=0 "
            "that reproduces un-throttled behaviour exactly."
        ),
    )
    FMP_RETRY_BACKOFF_SECONDS: float = Field(
        default=2.0,
        description=(
            "Base seconds for the FMP retry backoff; attempt N waits "
            "FMP_RETRY_BACKOFF_SECONDS * 2**N unless the server sent a "
            "Retry-After header. The backoff counts toward the issuance "
            "spacing rather than being added on top of it."
        ),
    )
    FMP_COOLDOWN_THRESHOLD: int = Field(
        default=5,
        description=(
            "Consecutive FAILED FMP requests — 429, 5xx, or transport error "
            "alike — after which FMP calls are SKIPPED outright (no sleep, no "
            "request) for FMP_COOLDOWN_SECONDS, so an outage costs one round "
            "of failures and then falls straight through to the existing "
            "provider instead of paying a full timeout per symbol. Counting "
            "transport errors too is deliberate: from the caller's side "
            "'refusing us' and 'not answering us' have identical cost and "
            "identical remedy. 401 and 403 deliberately do NOT count — neither "
            "is evidence the host is unhealthy, and a cooldown cannot fix "
            "either. Requiring CONSECUTIVE failures keeps one flaky socket "
            "from opening it; a single served response clears the run and any "
            "open cooldown. 0 disables the cooldown; with "
            "FMP_MIN_REQUEST_INTERVAL_SECONDS=0 and FMP_MAX_RETRIES=0 that "
            "reproduces un-throttled behaviour exactly."
        ),
    )
    FMP_COOLDOWN_SECONDS: float = Field(
        default=300.0,
        description=(
            "How long the FMP cooldown stays open once FMP_COOLDOWN_THRESHOLD "
            "consecutive failed requests have been seen. Affects FMP only — "
            "every other data source keeps running normally throughout, and "
            "the cooldown self-expires so a recovered account resumes without "
            "operator action (unlike a per-process latch, which would pin a "
            "multi-hour daemon on the fallback after a single bad minute)."
        ),
    )
    # ── FMP byte ledger and bulk-job admission (data/fmp_usage.py) ────────────
    FMP_USAGE_METER_ENABLED: bool = Field(
        default=True,
        description=(
            "Record every FMP response's bytes in LOCAL_DATA_ROOT/fmp_usage/ledger.db and "
            "enforce bulk-job admission and the 500 MB/day EOD runaway cap per process "
            "label. Off: nothing is metered, bulk jobs run unmetered (logged) and no cap "
            "applies (docs/FMP_INTEGRATION.md §13)."
        ),
    )
    FMP_PLAN_30D_LIMIT_MB: int = Field(
        default=20000,
        ge=0,
        description=(
            "The BASE FMP plan's rolling 30-day data limit, in MB (1 MB = 1,000,000 bytes). "
            "Never edited for a temporary boost: use FMP_PLAN_BOOST_MB / "
            "FMP_PLAN_BOOST_UNTIL, which end on their own. Bulk jobs may use at most 0.9 x "
            "the limit in force, minus usage and 30 days of the non-job rate."
        ),
    )
    FMP_PLAN_BOOST_MB: int = Field(
        default=0,
        ge=0,
        description=(
            "Extra 30-day MB a temporary FMP data boost adds to FMP_PLAN_30D_LIMIT_MB while "
            "the time is before FMP_PLAN_BOOST_UNTIL. 0 = no boost. While a boost is active, "
            "admission also requires the window projected to FMP_PLAN_BOOST_UNTIL to fit 0.9 x "
            "the base plan, so what is downloaded during the boost still fits once it ends."
        ),
    )
    FMP_PLAN_BOOST_UNTIL: Optional[datetime] = Field(
        default=None,
        description=(
            "When the FMP boost ends (ISO datetime; a naive value is US/Eastern). None = no "
            "boost. After this time the limit is the base plan again with no edit. If the "
            "boost renews, move it forward by a month; if it is cancelled, leave it."
        ),
    )
    FMP_BULK_DAILY_BUDGET_MB: int = Field(
        default=1500,
        ge=0,
        description=(
            "MB that admitted FMP bulk jobs (lab bar loads, refresh_validations, the forecast "
            "backfill) may reserve per bulk day (noon ET to noon ET, so one evening+night "
            "window is one day)."
        ),
    )
    FMP_BULK_WEEKLY_BUDGET_MB: int = Field(
        default=4000,
        ge=0,
        description="MB that admitted FMP bulk jobs may reserve over any trailing 7 days.",
    )

    @field_validator("FMP_PLAN_BOOST_UNTIL", mode="before")
    @classmethod
    def _blank_boost_until_is_none(cls, v: Any) -> Any:
        """An empty .env value means no boost, not a parse error."""
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    # ── FMP feed master gates (all default True by explicit operator decision) ───
    FMP_QUOTES_ENABLED: bool = Field(
        default=True,
        description=(
            "Two-gate capability switch for FMP-sourced quotes, independent "
            "of FMP_BARS_ENABLED. Defaults True by explicit operator decision. "
            "Requires MARKET_DATA_PROVIDER='fmp' to route get_latest_quote() to FMP. "
            "Note: operator accepted risk of switching primary quote provider to FMP."
        ),
    )
    FMP_BARS_ENABLED: bool = Field(
        default=True,
        description=(
            "Two-gate capability switch for FMP-sourced OHLCV bars, "
            "independent of FMP_QUOTES_ENABLED. Defaults True by explicit operator decision, "
            "accepting that scripts/verify_fmp_bars.py has not been run against a live "
            "account in this sandbox (no live-market network access). Requires "
            "MARKET_DATA_PROVIDER='fmp'. Read FMP_BARS_ADJUSTMENT before changing it: "
            "'dividend-adjusted' matches incumbent yfinance split+dividend adjustment, and an "
            "adjustment-convention mismatch corrupts every return series, indicator, GARCH fit "
            "and backtest -- and does so PLAUSIBLY (nothing fails loudly)."
        ),
    )
    FMP_FUNDAMENTALS_ENABLED: bool = Field(
        default=True,
        description=(
            "Two-gate capability switch for FMP-sourced fundamentals. "
            "Defaults True by explicit operator decision. Requires "
            "FUNDAMENTALS_SOURCE='fmp' to route get_fundamentals() to FMP."
        ),
    )
    FMP_ANALYST_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the FMP analyst feed (price-target consensus + "
            "grades summary) as DIAGNOSTIC dashboard columns. Defaults True by "
            "explicit operator decision. Single gate — diagnostic only. "
            "Deliberately never a SignalModule and never in SIGNAL_WEIGHTS: "
            "FMP serves only the CURRENT consensus and targets get revised, so "
            "there is no point-in-time history to backtest against."
        ),
    )
    FMP_EARNINGS_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the FMP earnings calendar/surprise feed. Defaults "
            "True by explicit operator decision. When on, FMP becomes a SECOND "
            "source for the existing Earnings_Date column and "
            "is not limited to a 30-day forward window. Single gate."
        ),
    )
    FMP_NEWS_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the FMP company-news feed (data.fmp_client."
            "stock_news, wrapping /news/stock). Defaults True by explicit "
            "operator decision. When True AND FMP_API_KEY is set, FMP becomes "
            "the PRIMARY provider for company headlines (signals/news_catalyst.py::"
            "fetch_company_headlines is FMP-only; Finnhub was removed 2026-09) "
            "and 'fmp_news' becomes eligible for SENTIMENT_SOURCES. NOTE (2026-11): "
            "/news/stock is OUT OF PLAN on this deployment's FMP account (the "
            "client latches it as not-in-plan: HTTP 402/403, logged once per "
            "process, see data/fmp_client.py and output/fmp_plan_skips.json), so "
            "here the feed yields nothing and consumers degrade to the other "
            "news sources. An earlier 2026-08 live check saw >=6 months of "
            "history with from/to + page/limit pagination on a different plan "
            "tier; do not read the default True as 'verified on this plan'. "
            "Deliberately does NOT touch /news/press-releases -- that "
            "endpoint returned a plan-entitlement rejection ('Restricted "
            "Endpoint') against the account this integration was verified "
            "with; see docs/FMP_INTEGRATION.md."
        ),
    )
    FMP_MACRO_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the FMP macro feed (treasury rates + the named "
            "series in FMP_ECON_INDICATORS), written into the EXISTING "
            "macro_history table under FRED-compatible series IDs. Defaults True "
            "by explicit operator decision. FMP SUPPLEMENTS FRED, it cannot replace it: "
            "VIXCLS and BAMLH0A0HYM2 (HY OAS) have no Starter equivalent and "
            "compute_hmm_risk_on_probability needs VIXCLS. Single gate."
        ),
    )
    FMP_ECON_CALENDAR_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the FMP economics calendar feed (/economic-calendar) "
            "as DIAGNOSTIC dashboard columns (Next_Macro_Event, Next_Macro_Event_Date). "
            "Defaults True by explicit operator decision. Broadcasts market-wide upcoming "
            "macro events (CPI, FOMC, NFP) to all rows. Single gate, one request per cycle. "
            "Deliberately never a SignalModule and never in SIGNAL_WEIGHTS: diagnostic only. "
            "Note: this endpoint's Starter-tier entitlement status has not been confirmed "
            "against a live account -- degrades gracefully to empty/NaN on entitlement rejection."
        ),
    )
    FMP_INSIDER_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the FMP insider-trading statistics feed "
            "(diagnostic Insider_Purchases_Q / Insider_Sales_Q / "
            "Insider_Buy_Sell_Ratio columns). Defaults True by "
            "explicit operator decision. Gated by FMP_INSIDER_MIN_LAG_DAYS "
            "to avoid lookahead revisions. Single gate."
        ),
    )
    FMP_SECTOR_SNAPSHOT_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the dated FMP sector P/E + sector performance "
            "snapshots (diagnostic Sector_PE / Sector_1D_Change columns). "
            "Defaults True by explicit operator decision. Two requests per "
            "cycle total regardless of universe size. Single gate."
        ),
    )
    FMP_PEERS_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the on-demand GET /data/peers/{symbol} "
            "endpoint (api/data_api.py) for the webapp's 'Suggest peers for "
            "this ticker' affordance on SymbolComparison. Defaults True by "
            "explicit operator decision."
        ),
    )
    FMP_UNIVERSE_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for using FMP's historical S&P 500 constituent-"
            "changes endpoint (data/fmp_client.py::historical_sp500_changes) "
            "as the PRIMARY source for universe_engine.py's point-in-time "
            "survivorship-bias reconstruction, with the legacy Wikipedia "
            "'Selected changes' table scrape demoted to a fallback -- that "
            "table was removed from the live Wikipedia page entirely as of "
            "2026-08, which is what necessitated this feed. Defaults True by "
            "explicit operator decision, accepting that this endpoint has NOT "
            "been verified against a live FMP account (endpoint path/field "
            "names are best-effort from public docs only). "
            "data/fmp_universe.py::fetch_sp500_changes_via_fmp short-circuits "
            "to [] on any failure, falling through to the Wikipedia path. "
            "Wikipedia's current-constituents table (unaffected by the "
            "removal above) always stays the source of truth for the CURRENT "
            "roster regardless of this flag; only the historical changes "
            "half is FMP-eligible."
        ),
    )
    FMP_SCREENER_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the symbol-search/sector-industry-screener "
            "feed (data/fmp_screener.py, wrapping data/fmp_client.py's "
            "search_name/search_symbol/company_screener/available_sectors/"
            "available_industries) behind GET /data/symbol-search, "
            "GET /data/screener, and GET /data/screener/filters "
            "(api/data_api.py) -- one flag covers all four, matching "
            "FMP_PEERS_ENABLED's single-gate reasoning since they're the "
            "same read-only, on-demand call-site cadence. Defaults True by "
            "explicit operator decision, accepting that this endpoint set "
            "has NOT been verified against the operator's own FMP_API_KEY/"
            "tier in this sandbox (verified live 2026-08 only via an "
            "external FMP MCP connector on a different account -- see "
            "docs/FMP_INTEGRATION.md §9). data/fmp_screener.py degrades to "
            "[] on any failure, never raises."
        ),
    )
    FMP_PROFILE_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the FMP company profile wrapper "
            "(data/fmp_client.py::company_profile, /profile) used by the "
            "'Explain This Ticker' panel's GET /data/explain/{symbol} "
            "endpoint. Defaults True by explicit operator decision, "
            "accepting that this endpoint has NOT been verified against a "
            "live FMP account -- field names (companyName/description/"
            "sector/industry/exchange/website/ceo are typical FMP fields; "
            "the market-cap field name is genuinely ambiguous between "
            "mktCap and marketCap) are best-effort guesses -- see "
            "docs/FMP_INTEGRATION.md §10 and scripts/verify_fmp_profile.py "
            "before trusting this live. company_profile() never raises and "
            "degrades to None on any failure or when disabled/unconfigured, "
            "with zero network calls when this flag is False."
        ),
    )
    # ── FMP behavior knobs ───────────────────────────────────────────────
    FMP_FALLBACK_ENABLED: bool = Field(
        default=True,
        description=(
            "When True (default), an FMP failure falls through to the existing "
            "provider chain for that kind (quotes/bars: FMP -> yfinance; "
            "fundamentals: FMP -> Yahoo statement-derived -> raw "
            "yfinance .info), logging a WARNING naming the provider, symbol "
            "and exception so a silent fallback can never masquerade as "
            "success. When False the chain is [primary] only and a failure "
            "propagates exactly as it does today -- use it to prove FMP is "
            "actually serving, rather than being quietly rescued."
        ),
    )
    FMP_QUOTES_REALTIME: bool = Field(
        default=True,
        description=(
            "Whether FMP-served quotes may be labelled real-time (is_stale=False). "
            "Defaults True by explicit operator decision, NOT because this was "
            "confirmed: whether /quote is genuinely real-time on the Starter tier "
            "could not be verified from this sandbox, and claiming freshness that "
            "was not measured is exactly the kind of quiet fabrication CONSTRAINT "
            "#4 exists to prevent. Confirm against a live market open before "
            "trusting is_stale=False on this path in a live-capital deployment."
        ),
    )
    FMP_BARS_ADJUSTMENT: str = Field(
        default="dividend-adjusted",
        description=(
            "Which /historical-price-eod variant FMP bars are pulled from: "
            "'dividend-adjusted' (default), 'light', 'full', or "
            "'non-split-adjusted'. THIS IS NOT A COSMETIC CHOICE. 'light' and "
            "'full' are SPLIT-ONLY, while the incumbent yfinance path uses "
            "history(auto_adjust=True) — split AND dividend adjusted — so "
            "'dividend-adjusted' is the variant that MATCHES today's data. "
            "'full' is the obvious-looking pick and it is wrong. Changing this "
            "silently corrupts every return series, every indicator, every "
            "GARCH fit and every backtest, and it does so plausibly: nothing "
            "fails loudly, the numbers just quietly stop meaning what they "
            "did. Run scripts/verify_fmp_bars.py (max abs relative close diff "
            "< 1e-4) before trusting any value here, and note that price_bars "
            "has a (symbol, date) PK — flipping this on an existing DB SPLICES "
            "two adjustment conventions into one series at the cutover date, "
            "which no test catches. Delete price_bars and re-backfill instead."
        ),
    )
    # 2026-12-01 (branch fmp-pr2b-eod-bar-store, plan .claude/fmp_bar_store_implementation_plan.md
    # section 4.5): the one FMP daily-bar store for studies and bulk jobs. Ships on.
    EOD_BAR_STORE_ENABLED: bool = Field(
        default=True,
        description=(
            "Studies and bulk jobs (the paper lab, scripts/refresh_validations.py, the harness's "
            "SPY overlay, the forecast backfill) read FMP daily-bar history through "
            "data/eod_bar_store.py (LOCAL_DATA_ROOT/fmp_eod_bars.db), fetching only inside an "
            "admitted job and only what the store lacks. False turns the store into a metered "
            "pass-through (each job fetches its whole window again, nothing is stored) AND STOPS "
            "THE LAB: lab reads and sleeve targets refuse to build without the store's complete "
            "manifest. The daemon's own bars (price_bars) are unaffected."
        ),
    )
    FMP_ANALYST_REFRESH_HOURS: int = Field(
        default=24,
        description=(
            "Hours before a symbol's cached FMP analyst consensus is "
            "re-fetched. Analyst targets move on a multi-day cadence, so a "
            "24 h cadence costs one request per symbol per DAY instead of per "
            "cycle — the single largest steady-state rate-limit saving after "
            "batch-quote. Only consulted when FMP_ANALYST_ENABLED is True."
        ),
    )
    FMP_EARNINGS_REFRESH_HOURS: int = Field(
        default=12,
        description=(
            "Hours before a symbol's cached FMP earnings rows are re-fetched "
            "while a stored earnings date is within FMP_EARNINGS_NEAR_EVENT_DAYS "
            "of today (FMP PR 3; other symbols use FMP_EARNINGS_STALE_HOURS). "
            "Shorter than the analyst cadence because a reported actual lands "
            "on a known day and is worth picking up the same session. Only "
            "consulted when FMP_EARNINGS_ENABLED is True."
        ),
    )
    FMP_EARNINGS_NEAR_EVENT_DAYS: int = Field(
        default=2,
        ge=0,
        le=30,
        description=(
            "FMP PR 3: a symbol whose stored next earnings date is within this "
            "many days of today (either side) is re-fetched every "
            "FMP_EARNINGS_REFRESH_HOURS, because the date can still move and the "
            "reported actual lands after the report. Every other symbol is "
            "re-fetched every FMP_EARNINGS_STALE_HOURS. Only consulted when "
            "FMP_EARNINGS_ENABLED is True."
        ),
    )
    FMP_EARNINGS_STALE_HOURS: int = Field(
        default=48,
        ge=1,
        le=48,
        description=(
            "FMP PR 3: hours before a symbol with no earnings date near today "
            "(FMP_EARNINGS_NEAR_EVENT_DAYS) has its FMP earnings rows re-fetched "
            "(FMP can reschedule a date). Jittered per symbol to 0.75-1.0x. At "
            "most 48: the paper earnings blackout and its rule-study arm read a "
            "row last fetched more than 72 h ago as earnings_date_unavailable "
            "(execution/paper_entry_rules.py::EARNINGS_MAX_FETCH_AGE_HOURS). "
            "The interval alone does not cover a weekend (a Thursday fetch "
            "would be 80-92 h old by Monday 04:00 ET), so before a long closed "
            "period the earnings feed also refetches any row that would be "
            "over 60 h old when the next automatic window opens, from the "
            "first cycle where a fetch would satisfy that (16:00 ET on a "
            "Friday; the daemon must run a cycle between then and 20:00 ET). "
            "Only consulted when FMP_EARNINGS_ENABLED is True."
        ),
    )
    FMP_EARNINGS_FETCH_LIMIT: int = Field(
        default=12,
        ge=0,
        le=500,
        description=(
            "FMP PR 6: rows requested per /earnings call (newest first). Default "
            "12 = the next two scheduled dates plus about ten reported quarters "
            "(2.5 years), which is everything the paper earnings blackout, "
            "Days_To_Earnings, the trailing surprise and the news catalyst read "
            "(about 89% fewer bytes than the full history). The stored "
            "earnings_events archive is not trimmed. 0 = the old behaviour "
            "(full history on every call). The research scripts "
            "(lab_backtest, backfill_news_history) always fetch the full "
            "history. Only consulted when FMP_EARNINGS_ENABLED is True or the "
            "news catalyst / catalyst calendar fall back to FMP."
        ),
    )
    FMP_DIVIDENDS_RECENT_LIMIT_ENABLED: bool = Field(
        default=True,
        description=(
            "FMP PR 6: when True, the paper corporate-actions step and the "
            "catalyst calendar ask FMP /dividends for only the recent rows they "
            "read (limit=N, newest first; the paper step sizes N from the age "
            "of the position and widens once if the page does not cover it) "
            "instead of the full history. The fundamentals static cache always "
            "keeps the full history (dividend growth needs about 6.5 years). "
            "False = the old full-history call everywhere."
        ),
    )
    FMP_INSIDER_REFRESH_DAYS: int = Field(
        default=7,
        description=(
            "Days before a symbol's cached FMP insider statistics are "
            "re-fetched. Quarterly aggregates that only move as late Form 4s "
            "land, so a weekly cadence loses nothing. Only consulted when "
            "FMP_INSIDER_ENABLED is True."
        ),
    )
    FMP_INSIDER_MIN_LAG_DAYS: int = Field(
        default=45,
        description=(
            "Minimum days a quarter must have been CLOSED before its FMP "
            "insider aggregate is consumed. Form 4s keep landing after a "
            "quarter ends, so a freshly-closed quarter's aggregate is still "
            "changing underneath us and reading it early means reading a "
            "number that will be revised. 45 is a deliberate CONSERVATIVE "
            "JUDGMENT CALL, not a derived constant — there is no published "
            "filing-completeness curve behind it; it is set here so an "
            "operator can widen it if they observe late revisions."
        ),
    )
    FMP_NEWS_PAGE_LIMIT: int = Field(
        default=100,
        description=(
            "Articles requested per /news/stock page (the 'limit' query "
            "param). 100 matches the page size verified live 2026-08 against "
            "a real FMP key over a multi-day window. Only consulted when "
            "FMP_NEWS_ENABLED is True."
        ),
    )
    FMP_NEWS_MAX_PAGES: int = Field(
        default=10,
        description=(
            "Hard ceiling on pages fetched per symbol per call into "
            "data.fmp_client.stock_news, bounding a wide backfill window "
            "(e.g. scripts/backfill_news_history.py --months 6) so a dense "
            "news day/symbol cannot loop indefinitely. Once the ceiling is "
            "reached the remaining (older) articles in the window are simply "
            "not fetched -- callers that need full coverage should narrow "
            "--months or accept the honest gap (CONSTRAINT #4: never a "
            "fabricated substitute for the missing pages, just fewer real "
            "rows). Only consulted when FMP_NEWS_ENABLED is True."
        ),
    )
    FMP_NEWS_INCREMENTAL_PAGE_LIMIT: int = Field(
        default=20,
        ge=1,
        le=1000,
        description=(
            "FMP PR 3: articles per /news/stock page when the persisted news "
            "store (data/fmp_news_store.py) already covers a symbol's window "
            "and only the newest gap is fetched. Paging stops at a short page "
            "or one that reaches an article already stored, so a quiet hour "
            "costs one page of this size per symbol. Only consulted when "
            "FMP_NEWS_ENABLED is True."
        ),
    )
    FMP_NEWS_BATCH_SYMBOLS: int = Field(
        default=20,
        ge=0,
        le=25,
        description=(
            "FMP PR 5: warm symbols (news store coverage current, not "
            "recent, not lagging) are refreshed together, this many per "
            "/news/stock?symbols=A,B,C merged-stream request, instead of one "
            "(max 25: FMP silently answers only for the first 25 listed "
            "symbols, probed live 2026-12-01, so 20 leaves a margin; "
            "data/fmp_news_store.py also caps the chunk at 25 in code). "
            "request per symbol (data/fmp_news_store.py::refresh_batch, called "
            "once per news catalyst cycle). Coverage advances only for a "
            "complete, in-order batch walk; every other symbol keeps the "
            "per-symbol path. 1 or 0 disables batching. Only consulted when "
            "FMP_NEWS_ENABLED is True."
        ),
    )
    FMP_NEWS_BATCH_PAGE_LIMIT: int = Field(
        default=20,
        ge=1,
        le=250,
        description=(
            "FMP PR 5: articles per page of the merged batch news stream "
            "(see FMP_NEWS_BATCH_SYMBOLS). Paging stops at a short page or one "
            "that reaches an article already stored, so a quiet hour costs one "
            "page per batch. Only consulted when FMP_NEWS_ENABLED is True."
        ),
    )
    NEWS_HEADLINE_FULL_REFRESH_SECONDS: float = Field(
        default=604800.0,
        ge=0.0,
        description=(
            "Safety re-walk period of the persisted FMP news store "
            "(data/fmp_news_store.py; default 7 days): after it, a symbol's "
            "whole window is fetched again (FMP_NEWS_PAGE_LIMIT pages) to pick "
            "up articles FMP indexed late or edited. Each symbol's interval is "
            "jittered deterministically to 0.5-1.0x this value so the universe "
            "does not re-walk in one cycle. Between re-walks a cycle fetches "
            "only the newest gap. 0 makes every call a full walk."
        ),
    )
    FMP_ECON_INDICATORS: str = Field(
        default="unemploymentRate",
        description=(
            "FMP /economic-indicators series name fetched when "
            "FMP_MACRO_ENABLED is True (currently 'unemploymentRate' alone is "
            "supported by data/fmp_macro.py::fetch_unemployment_rate). "
            "Note these series ARE revised and FMP serves the latest vintage, "
            "so they are not point-in-time safe (the same limitation FRED "
            "already has here) and must stay out of the PIT audit."
        ),
    )
    FMP_MAX_SECONDS_PER_CYCLE: float = Field(
        default=120.0,
        description=(
            "Wall-clock budget (seconds) for ALL FMP requests in one pipeline "
            "cycle, following the ETF_HOLDINGS_MAX_SECONDS_PER_CYCLE "
            "precedent (that setting was retired with ETF holdings in 2026-09). Needed because FMP_MIN_REQUEST_INTERVAL_SECONDS makes "
            "issuance serial: ~100 requests at 0.25 s spacing is ~25 s of pure "
            "waiting, and a cold cache is several times that. Once the budget "
            "is spent, the remaining symbols degrade to NaN for that cycle "
            "rather than overrunning it — an honest gap, never a fabricated "
            "value (CONSTRAINT #4)."
        ),
    )

    # --- Robinhood portfolio snapshot (data/robinhood_portfolio.py — TOTP login) ---
    # Read-only; used for account state only. No order functions anywhere in that
    # module. data/robinhood_portfolio.py reads these directly from os.environ so
    # they are never stored in a Settings object (avoiding accidental logging);
    # they are declared here for .env documentation + pydantic-settings consistency.
    RH_USERNAME: Optional[str] = Field(
        default=None,
        description="Robinhood account email for TOTP-authenticated read-only portfolio snapshot.",
    )
    RH_PASSWORD: Optional[str] = Field(
        default=None,
        description="Robinhood account password for TOTP-authenticated read-only portfolio snapshot.",
    )
    # RH_MFA_SECRET (Base32 TOTP secret) was removed when Robinhood login moved
    # to device-approval push (data.robinhood_login_worker) — passing an
    # mfa_code short-circuits the push workflow entirely, so a TOTP secret is
    # no longer usable here. See docs/settings_liveness.json history / the PR
    # that retired it for the full rationale.
    #
    # data.robinhood_portfolio.fetch_account_snapshot()'s Tier 3 (live fetch) runs
    # automatically whenever the cached snapshot is older than max_age_hours (default
    # 20h) — every one of its ~8 call sites (GUI panels, the MCP server, the Pilots/
    # data APIs, portfolio_sync, llm_commentary) inherits this. Under device-approval
    # login, an unattended Tier-3 attempt can never succeed (it needs a human to tap
    # approve on their phone) — it only ever raises RobinhoodApprovalRequired and
    # dead-letters. Default False reflects that: live login only happens when
    # explicitly forced (the webapp's Connect/Refresh flows, or the daemon's
    # ROBINHOOD_SCHEDULED_LOGIN_ENABLED login, all of which run the login in a
    # supervised, killable worker a human is expected to be watching); every other
    # caller gets the best available cached
    # snapshot regardless of staleness rather than spawning a doomed login attempt
    # every cycle. Set True to restore the old always-attempt behavior (meaningful
    # only if a future login mode restores unattended capability).
    ROBINHOOD_AUTO_REFRESH_ENABLED: bool = Field(
        default=False,
        description=(
            "When True, fetch_account_snapshot() automatically re-logs-in to "
            "Robinhood whenever the cached snapshot exceeds max_age_hours. Default "
            "False: device-approval login needs a human to tap approve, so an "
            "unattended background attempt can never succeed — live login only "
            "happens when explicitly forced (the webapp's Connect/Refresh flows, "
            "or the daemon's ROBINHOOD_SCHEDULED_LOGIN_ENABLED weekday-morning "
            "login); all other callers get the cached snapshot regardless of "
            "staleness. When True, unattended logins are still limited "
            "(2026-12-21): only on NYSE trading days, not before "
            "ROBINHOOD_SCHEDULED_LOGIN_TIME_ET while the scheduled login is on, "
            "and at most one unanswered attempt per US/Eastern day (any "
            "successful login clears it). Forced refreshes are never limited. "
            "The daemon's pipeline cycle never logs in, whatever this says "
            "(2026-12-21): it reads the cached snapshot only."
        ),
    )
    # Daemon-scheduled daily Robinhood device-approval login (shrink step 5,
    # operator decision 6): main.py's 08:45 ET launchd run used to be what
    # triggered the day's login prompt; with main.py retired the daemon runs
    # it itself at a fixed weekday time so the approval push arrives when the
    # operator can tap it. Off by default -- zero behaviour change until
    # enabled. See desktop/daemon_runtime.py::maybe_run_scheduled_robinhood_login.
    ROBINHOOD_SCHEDULED_LOGIN_ENABLED: bool = Field(
        default=False,
        description=(
            "When True, the orchestrator daemon starts ONE Robinhood 'refresh' "
            "device-approval login per US/Eastern weekday at/after "
            "ROBINHOOD_SCHEDULED_LOGIN_TIME_ET, if the cached account snapshot "
            "is older than today's scheduled time (or missing). Sends a real "
            "approval push to the operator's phone. Non-blocking; single-flight "
            "with the webapp's Refresh button; deduped per ET day across daemon "
            "restarts. No holiday calendar. Runs on the daemon's timer thread: "
            "turning it on takes effect live when that thread already exists "
            "(ORCHESTRATOR_INTERVAL_SECONDS > 0), otherwise at the next daemon "
            "restart."
        ),
    )
    ROBINHOOD_SCHEDULED_LOGIN_TIME_ET: str = Field(
        default="08:40",
        description=(
            "US/Eastern wall-clock time (\"HH:MM\", 24-hour) of the daemon's "
            "daily scheduled Robinhood login (see "
            "ROBINHOOD_SCHEDULED_LOGIN_ENABLED). An invalid value disables the "
            "scheduled login with a warning; it never crashes settings load."
        ),
    )
    ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET: str = Field(
        default="18:00",
        description=(
            "US/Eastern evening cut-off (\"HH:MM\", 24-hour) for the daemon's "
            "scheduled Robinhood login: a login is only STARTED between "
            "ROBINHOOD_SCHEDULED_LOGIN_TIME_ET and this time on a weekday. A "
            "daemon that first wakes after the cut-off does nothing that day "
            "(and does not mark the day attempted); the next attempt is the "
            "next weekday's scheduled time. An invalid value, or a cut-off at "
            "or before the scheduled time, disables the scheduled login with a "
            "warning; it never crashes settings load."
        ),
    )
    # data/robinhood_login.py's killable-subprocess login worker. All three
    # default to values measured/estimated against robin_stocks' own device-
    # approval wait windows (authentication.py's two 120s walls back-to-back)
    # plus interpreter startup and network round-trips -- see
    # docs/known_issues or the introducing PR for the full derivation.
    RH_LOGIN_DEADLINE_SECONDS: int = Field(
        default=180,
        description=(
            "Hard wall-clock deadline for one device-approval login attempt, from "
            "worker start to a terminal result. The worker is SIGKILLed if it "
            "hasn't produced a result by then -- about the longest a human will "
            "hold their phone waiting for a push notification."
        ),
    )
    RH_LOGIN_GRACE_SECONDS: int = Field(
        default=5,
        description=(
            "SIGTERM-to-SIGKILL grace period when a login worker is cancelled or "
            "hits its deadline."
        ),
    )
    RH_LOGIN_STARTUP_SECONDS: int = Field(
        default=30,
        description=(
            "If the login worker process hasn't emitted its first 'started' event "
            "within this many seconds, it's treated as a failed launch (bad "
            "interpreter, import error) and killed rather than waited out for the "
            "full RH_LOGIN_DEADLINE_SECONDS."
        ),
    )
    # --- Broker closed-trade ingest (data/broker_fills_store.py, 2026-08) ---
    # Root cause fixed: data/robinhood_orders.py's FIFO reconstruction engine
    # existed but was never fed a real fetcher (the only production caller,
    # pilots/realized.py, deliberately injects an empty one to avoid triggering
    # a login on a web request), and even a real fetch would have crashed on a
    # dead `from data.robinhood_portfolio import _login` import left over from
    # the device-approval login rewrite. These settings gate the fix: the
    # login worker now also ingests real filled-order history into a durable
    # store (data/broker_fills_store.py) during a `refresh` login,
    # instead of the operator's real sells being invisible everywhere in the
    # platform. See docs/known_issues/robinhood_order_history_window_and_fifo_limits.md.
    BROKER_TRADE_INGEST_ENABLED: bool = Field(
        default=True,
        description=(
            "When True (the fix itself -- a deliberate exception to 'new "
            "settings default to today's behavior'), the Robinhood login "
            "worker also fetches and durably persists the operator's real "
            "filled-order history during a `refresh` login, alongside the "
            "account snapshot it already fetches. Set False to restore the "
            "old behavior where no real broker trade ever reaches the "
            "platform."
        ),
    )
    RH_ORDER_INGEST_BUDGET_SECONDS: int = Field(
        default=60,
        description=(
            "Wall-clock budget for the in-worker orders ingest (pagination + "
            "instrument-symbol resolution), bounded well inside "
            "RH_LOGIN_DEADLINE_SECONDS so a slow ingest can never turn a "
            "successful account-snapshot refresh into a reported login "
            "timeout. On exhaustion the worker logs a WARNING, persists "
            "whatever resolved so far, and moves on."
        ),
    )
    RH_ORDER_SYMBOL_RESOLVE_MAX: int = Field(
        default=200,
        description=(
            "Cap on the number of instrument-URL -> ticker symbol resolutions "
            "(one Robinhood API call each) performed per ingest. A durable "
            "resolver cache (data/broker_fills_store.py's "
            "BrokerInstrumentSymbol table) means only the FIRST ingest for a "
            "given instrument pays this cost; later ingests reuse the cached "
            "resolution. An order whose instrument can't be resolved within "
            "the cap is skipped (never fabricated), same as an unresolvable "
            "instrument today."
        ),
    )
    # --- Universe retention for recently-closed positions (2026-08) ---
    # Without this, a sold-to-zero symbol drops out of held/watchlist/discovered
    # instantly and silently -- no "sold" state, just gone from analysis. This
    # keeps it visible to the advisory pipeline for a bounded window after the
    # sell, keyed off the operator's REAL Robinhood sell fills (see
    # BROKER_TRADE_INGEST_ENABLED above), not internal paper trades.
    CLOSED_POSITION_RETENTION_DAYS: int = Field(
        default=180,
        description=(
            "Keep a fully-sold symbol in the analysis universe (pipeline/"
            "advisory_inputs.py's build_universe_detailed, data/portfolio_sync.py's "
            "resolve_universe) for "
            "this many days after its most recent real Robinhood SELL fill, "
            "even after it drops out of held positions. A deliberate change "
            "to today's behavior. 0 disables retention entirely, restoring "
            "the pre-2026-08 universe exactly. A symbol that was bought but "
            "never sold is unaffected -- retention keys off the last SELL "
            "only."
        ),
    )
    CLOSED_POSITION_RETENTION_MAX_SYMBOLS: int = Field(
        default=25,
        description=(
            "Cap on how many recently-closed symbols CLOSED_POSITION_RETENTION_DAYS "
            "can add to the universe in one cycle (most-recently-sold first). "
            "Bounds the added per-cycle pipeline cost (a bars fetch plus a full "
            "advisory evaluation per retained symbol) on an account with a "
            "long trading history."
        ),
    )
    # --- Broker-trade fallback for MAE/MFE/Edge Ratio (evaluation_engine.py) ---
    EVAL_BROKER_TRADES_ENABLED: bool = Field(
        default=True,
        description=(
            "When True, evaluate_portfolio() falls back to broker-reconstructed "
            "closed trades (data/broker_fills_store.py) for MAE/MFE/'Edge "
            "Ratio' on symbols with no internal transactions_store trade "
            "history. Internal history always wins when present. Default True since 2026-11-21 (operator: features ship on); "
            "False restores the old behavior (those metrics stay NaN "
            "for a symbol with no internal trade history). This NEVER writes "
            "transactions_store's `trades` table and never reaches any "
            "position-sizing path -- see data/broker_fills_store.py's module "
            "docstring for why that isolation is structural, not just "
            "convention. A broker-reconstructed trade carries no `conviction` "
            "(the platform never issued a recommendation for a manual "
            "discretionary trade), so evaluation_engine.calibration_curve's "
            "existing conviction dropna already excludes these rows "
            "regardless of this flag."
        ),
    )
    # --- Order management (execution/order_manager.py) ---
    # When True the orchestrator logs intended orders but never submits them.
    # Override via CLI --dry-run flag or DRY_RUN=true in .env.
    DRY_RUN: bool = Field(default=False, description="Log orders but do not submit to broker.")
    

    # --- Advisory-only mode (Tier 5.1, 2026-06) ---
    # When True (the project default), the entire broker-execution surface is
    # quarantined: main_orchestrator._execute_broker_orders() returns
    # immediately with an INFO log, the GUI Strategy Matrix mode toggle is
    # disabled, and preflight_check.py drops the broker-readiness checks
    # (paper_trading_mode / dry_run_disabled / ...) in favour of
    # a single advisory_only_active check.  This is a HARDER guarantee than
    # DRY_RUN: DRY_RUN is enforced inside OrderManager (which can be bypassed
    # by a future caller); ADVISORY_ONLY is enforced at the orchestrator-level
    # ``_execute_broker_orders`` gate AND surfaced in every GUI tab as a
    # persistent banner, so the operator cannot click into Live by mistake.
    #
    # Set to False ONLY if you have explicitly re-enabled the broker stack
    # and intend to submit orders.  Both flags must agree (ADVISORY_ONLY=false
    # AND DRY_RUN=false AND PAPER_TRADING=false) to go live -- which, since
    # Alpaca was removed (2026-09-30), means the automated pipeline places NO
    # orders; real trades go only through the Robinhood execution queue.
    ADVISORY_ONLY: bool = Field(
        default=True,
        description=(
            "When True, ALL broker order submission is suppressed. The pipeline "
            "still runs end-to-end (signals, sizing, HTML report, JSON payload) "
            "but main_orchestrator._execute_broker_orders() returns immediately "
            "and the GUI Strategy Matrix execution-mode toggle is disabled. "
            "Set False ONLY when broker execution is intentionally re-enabled."
        ),
    )
    # --- Robinhood execution bridge (Tier 8, 2026-06) ---
    # Independent of ADVISORY_ONLY (which gates the pipeline's broker surface).  The
    # Robinhood Trading MCP is consumed by a Claude Code agent, NOT the headless
    # pipeline, so this flag only governs whether `execution/queue_builder.py`
    # emits a gated, dry-run `output/execution_queue.json` for that agent.
    #   off    — (default) emit nothing; zero behaviour change.
    #   review — paper/dry-run: emit the queue; the agent only ever calls the
    #            MCP `review_equity_order` (simulate), never `place_equity_order`.
    #   live   — the queue marks `allow_place=true` only when the risk gate passes
    #            AND the kill switch is clear; the agent STILL requires per-trade
    #            human confirmation before calling `place_equity_order`.
    # Rollout is strictly off -> review -> live; you never start at live.  An
    # unrecognised value coerces to `off` (fail-safe) via the validator below.
    ROBINHOOD_EXECUTION_MODE: str = Field(
        default="off",
        description="Robinhood execution-queue mode: off | review | live (default off).",
    )
    # Hard per-order notional ceiling (USD) applied when building the queue.
    # 0.0 means "unset" — the execution agent treats 0.0 as 'must configure a
    # cap before any live placement'.
    ROBINHOOD_MAX_NOTIONAL_PER_ORDER: float = Field(
        default=0.0,
        description="Max USD notional per Robinhood order when building the queue (0 = unset).",
    )
    # Real-money round-up (operator, 2026-11-25): a BUY the risk sizing put below
    # this many dollars is raised to it when the queue is built -- but only when
    # the floor fits under ROBINHOOD_MAX_NOTIONAL_PER_ORDER (when set), the
    # advisory's 5% single-name cap x equity and buying power; otherwise that
    # BUY is dropped (unknown buying power = dropped, fail closed; O1 on PR
    # #1390). Never for a BUY sized at 0 (fail-closed sizing stays 0). Opt-in
    # like every real-money switch: 0 (default) = off, the queue unchanged. A
    # DANGEROUS_KEYS member (settings_keysets.py): it can raise an order's size.
    ROBINHOOD_MIN_NOTIONAL_PER_ORDER: float = Field(
        default=0.0,
        ge=0.0,
        description=(
            "Min USD notional per Robinhood BUY when building the queue: a sized BUY "
            "below it is rounded up to it only when it fits under "
            "ROBINHOOD_MAX_NOTIONAL_PER_ORDER, the advisory 5% single-name cap and "
            "buying power; otherwise that BUY is dropped. Never for a BUY sized at 0 "
            "(0 = off)."
        ),
    )
    # Limit-order buffer in basis points (1 bps = 0.01%) applied when building the
    # execution queue.  0 (default) = MARKET orders, byte-identical to the legacy
    # behaviour.  A positive value flips every emitted intent to a LIMIT order and
    # stamps `limit_offset_bps` on it; the ACTUAL limit_price stays null in the
    # queue and is resolved DOWNSTREAM by the robinhood-execution skill from a live
    # MCP quote at review time, applying:
    #     BUY  limit <= quote * (1 + bps/10000)
    #     SELL limit >= quote * (1 - bps/10000)
    # (the headless pipeline has no live price, so it only carries the buffer).
    ROBINHOOD_LIMIT_BUFFER_BPS: int = Field(
        default=0,
        description=(
            "Limit-order buffer in basis points for the Robinhood queue "
            "(0 = MARKET orders; >0 = LIMIT orders, price resolved downstream)."
        ),
    )
    # Heuristic multiplier used by the check_overnight_liquidity MCP tool to approximate
    # depth notional from Average Daily Volume (ADV) in the absence of real Level-2 data.
    OVERNIGHT_LIQUIDITY_DEPTH_HEURISTIC: float = Field(
        default=0.01,
        description="Heuristic multiplier (e.g. 0.01 = 1% ADV) to approximate overnight depth notional.",
    )
    # execution/compose.py (cross-Pilot + advisory queue composer) reads a
    # per-source JSON file (output/queue_sources/<source_id>.json) for the
    # advisory pipeline and for every actively-followed Pilot. A follow's
    # source file is written only when the operator explicitly (re-)follows
    # via plan_follow -- there is no background job that keeps it fresh
    # (the "re-plan all follows" auto-refresh idea was deliberately cut from
    # this feature -- see docs/plans/AUTOPILOT_PLAN.md). Left unchecked, a
    # weeks-old target netted against today's account holdings would be
    # computed from a dead snapshot. Rather than silently netting against
    # arbitrarily stale data (or picking a threshold nobody chose), a single
    # source older than this is treated as CORRUPT for composition purposes:
    # the whole compose_and_emit() call is refused (nothing is written; the
    # last known-good execution_queue.json is left in place) rather than
    # emitting an order sized from a stale claim. 7 days is a conservative,
    # explicitly-owned default -- not a "correct" number, a judgment call:
    # long enough that a follow set once doesn't need re-confirming daily,
    # short enough that month-old Pilot rankings can never silently drive an
    # order. Applies uniformly to every source, including the advisory one
    # (freshly written every daemon cycle in normal operation, so this only
    # ever bites the advisory source when the pipeline itself hasn't run in
    # a week).
    QUEUE_SOURCE_MAX_AGE_SECONDS: float = Field(
        default=604800.0,
        description=(
            "Max age (seconds) of a queue_sources/*.json file before "
            "execution.compose.compose_and_emit refuses to compose (writes "
            "nothing, leaves the last queue in place). Default 7 days -- a "
            "deliberate, conservative judgment call, not a derived constant."
        ),
    )

    # Slack / Discord incoming-webhook URL for reconciliation drift alerts.
    ALERT_WEBHOOK_URL: Optional[str] = Field(
        default=None,
        description="Webhook URL for CRITICAL drift alerts (Slack/Discord incoming webhook).",
    )

    # --- Pre-trade risk gate (execution/risk_gate.py) ---
    MAX_CORRELATION: float = Field(
        default=0.85,
        description="Max absolute pairwise return correlation before a new position is blocked.",
    )
    DAILY_LOSS_LIMIT_PCT: float = Field(
        default=0.02,
        description="Halt new BUY orders when intraday P&L drops below this fraction of start-of-day equity.",
    )
    RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION: float = Field(
        default=0.005,
        ge=0.0,
        le=1.0,
        allow_inf_nan=False,
        description=(
            "Pre-trade risk gate, paper ledgers: the largest share of a ledger's equity "
            "that may sit in positions with no live quote (valued at cost by the paper "
            "store) while risk-increasing orders still trade. Up to it, the gate writes "
            "those positions down to $0 (sizes against equity minus their value, counts "
            "their cost as adverse heat, and measures the daily loss from equity minus "
            "their value) and start-of-day equity is still recorded; above it, or when "
            "one is short or its value cannot be measured, risk-increasing orders are "
            "blocked as before. Exits always run. A value equal to the limit passes. "
            "Default 0.005 (0.5%), below DAILY_LOSS_LIMIT_PCT, since the daily loss check "
            "counts the unpriced value as a loss (execution/unpriced_marks.py, 2026-11-30). "
            "Only the paper store reports unpriced marks; the Robinhood queue never does."
        ),
    )
    MAX_ORDER_RATE_PER_MIN: int = Field(
        default=10,
        description="Maximum order submissions in any 60-second rolling window.",
    )
    EXECUTION_PRIORITY_QUEUE_ENABLED: bool = Field(
        default=False,
        description=(
            "Opt-in: route OrderIntents through execution/priority_queue.py's "
            "leaky-bucket priority queue before submission, prioritizing "
            "risk-reducing (SELL/TRIM) intents over new BUYs when nearing the "
            "submission-rate budget. Does NOT replace or bypass "
            "MAX_ORDER_RATE_PER_MIN's hard cap (execution/risk_gate.py) or "
            "execution/kill_switch.py -- both remain the sole authorization "
            "gate, checked at submission exactly as before. False (default) "
            "preserves the exact current sequential per-row submission order "
            "-- matches the FORECAST_USE_GARCH_SIGMA opt-in convention."
        ),
    )
    EXECUTION_QUEUE_LEAK_RATE_PER_SEC: float = Field(
        default=2.0,
        description=(
            "Leaky-bucket drain rate (order submissions/sec) when "
            "EXECUTION_PRIORITY_QUEUE_ENABLED=true. Only paces submission "
            "ordering within a single cycle's queue drain. The drain never "
            "runs faster than 0.9 x MAX_ORDER_RATE_PER_MIN / 60 "
            "(execution/priority_queue.py::effective_leak_rate), so orders are "
            "not refused and dropped by that 60s rolling-window cap; <= 0 "
            "disables pacing."
        ),
    )
    HMM_RISK_OFF_BLOCK_THRESHOLD: float = Field(
        default=0.80,
        description="Block new long orders when HMM risk-off probability exceeds this. The Gaussian HMM models the underlying market regime. A higher value means the system is less likely to block trades (more aggressive), while a lower value makes it more sensitive to volatility and bear market conditions, halting long entries sooner.",
    )
    # Bear-regime "size down, don't block" (operator, 2026-11-23; plan
    # .claude/bear_regime_size_down_implementation_plan.md). Decides what a
    # high HMM risk-off reading does to a new long entry across the paper
    # pipeline and the agentic review: "size_down" lets it through at a
    # reduced size (regime multiplier floored at HMM_BEAR_MIN_SIZE_MULTIPLIER),
    # "block" restores the old veto everywhere (risk gate hmm_regime, agentic
    # preflight REGIME_RISK_OFF, raw regime multiplier, 25-point advisory
    # penalty). The kill switch, the RECESSION/CREDIT EVENT hard gate and every
    # missing-data fail-closed path are unchanged in both modes.
    HMM_REGIME_GATE_MODE: Literal["size_down", "block"] = Field(
        default="size_down",
        description=(
            "What a bear (HMM risk-off) regime does to new long entries. "
            "'size_down' (default) lets good-scoring BUYs through at a reduced size: "
            "the regime sizing multiplier is floored at HMM_BEAR_MIN_SIZE_MULTIPLIER, the "
            "risk gate's hmm_regime check passes with a size-down note, and the agentic "
            "preflight no longer vetoes on risk-off alone. 'block' restores the old "
            "behavior: no new longs while risk-off exceeds HMM_RISK_OFF_BLOCK_THRESHOLD. "
            "Crisis protections (kill switch, recession/credit-event hard gate, missing "
            "or stale data) apply in both modes."
        ),
    )
    HMM_BEAR_MIN_SIZE_MULTIPLIER: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        description=(
            "In HMM_REGIME_GATE_MODE='size_down', the smallest regime sizing multiplier a "
            "new long entry gets: the HMM risk-on probability is used when it is higher, "
            "this floor when it is lower. 0.25 means a bear-regime BUY is sized at no "
            "less than a quarter of its normal size. A missing HMM reading still sizes "
            "new entries at 0. Ignored in 'block' mode."
        ),
    )
    ADVISORY_MACRO_SCORE_PENALTY: int = Field(
        default=10,
        ge=0,
        le=100,
        description=(
            "Points the advisory engine subtracts from every score while the macro soft "
            "gate is on (VIX or Sahm above its threshold). Lower lets strong names still "
            "reach BUY in a volatile market; higher suppresses more. Was a fixed 25 until "
            "2026-11-23; HMM_REGIME_GATE_MODE='block' still uses 25 whatever this is set to."
        ),
    )
    # Agentic preflight regime re-check (execution/agentic_preflight.py,
    # operator-approved 2026-11-16; plan
    # .claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md).
    # The daemon's hmm_regime gate only runs when the queue is built (~hourly);
    # this re-reads the HMM at preflight time. Off by default (default-value
    # policy: a new trading-behavior setting keeps today's behavior until the
    # operator turns it on). A DANGEROUS_KEYS member (settings_keysets.py).
    AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED: bool = Field(
        default=True,
        description=(
            "When True, the agentic Robinhood preflight (execution/agentic_preflight.py) "
            "re-reads the live HMM risk-on probability and macro regime "
            "(pipeline.advisory_inputs.build_macro_dto) and vetoes every BUY when HMM "
            "risk-off (1 - risk-on) is above HMM_RISK_OFF_BLOCK_THRESHOLD, when the regime "
            "worsened since the intent was queued (context.regime), when either "
            "reading is unavailable, or when the SPY bars behind the HMM reading are "
            "more than agentic_preflight.REGIME_DATA_MAX_AGE_DAYS old or undated "
            "(fail closed). SELLs are never vetoed by it. "
            "Read by each preflight run; no restart needed."
        ),
    )
    RISK_GATE_ENFORCE_MARKET_HOURS: bool = Field(
        default=True,
        description="Block orders outside NYSE RTH (09:30–16:00 ET).",
    )

    # --- HMM regime detector (regime/hmm_regime.py, macro_engine.py) ---
    HMM_N_STATES: int = Field(
        default=3,
        description="Number of hidden states for the Gaussian HMM regime detector (bull/sideways/bear). A 3-state model typically classifies high, medium, and low volatility regimes. Changing this alters the fundamental clustering behavior of the regime model.",
    )
    HMM_RETRAIN_FREQ_DAYS: int = Field(
        default=7,
        description="Minimum days between HMM refits; fit() calls within this window of the last real fit are no-ops. A lower number means the model adapts faster to sudden market shifts (like flash crashes), but increases computational overhead and may cause temporary over-sensitivity to noise.",
    )
    HMM_COVARIANCE_TYPE: str = Field(
        default="diag",
        description="Covariance structure for Gaussian HMM (diag, full, spherical, tied). 'diag' assumes diagonal covariance; 'full' models cross-feature correlations.",
    )
    HMM_N_ITER: int = Field(
        default=150,
        description="Maximum number of EM iterations when fitting the Gaussian HMM.",
    )
    HMM_TOL: float = Field(
        default=1e-4,
        description="Convergence threshold for Gaussian HMM EM fitting algorithm.",
    )
    HMM_RISK_ON_DOWNGRADE_THRESHOLD: float = Field(
        default=0.30,
        description="Threshold below which rules-based RISK ON regime is downgraded to NEUTRAL if HMM risk-on probability is low.",
    )
    HMM_RISK_OFF_AGREEMENT_THRESHOLD: float = Field(
        default=0.70,
        description="HMM risk-off agreement threshold (1 - risk_on_prob) above which lowered kill-switch thresholds trigger during RECESSION.",
    )
    HMM_CREDIT_SPREAD_FEATURE_ENABLED: bool = Field(
        default=True,
        description="Whether to include a daily credit spread in the HMM feature matrix (the series is HMM_CREDIT_SPREAD_SERIES).",
    )
    HMM_CREDIT_SPREAD_SERIES: Literal["BAA10Y", "BAMLH0A0HYM2"] = Field(
        default="BAA10Y",
        description=(
            "FRED series the HMM uses as its credit spread while HMM_CREDIT_SPREAD_FEATURE_ENABLED. "
            "BAA10Y (Moody's Baa minus 10y Treasury, since 1986) is the default since 2026-11-23: "
            "FRED serves only ~3 years of the ICE high-yield OAS (BAMLH0A0HYM2), so with it the "
            "validation replay had an HMM reading on 10.8% of 2007-2026 days (none before 2024-04). "
            "BAA10Y tracks HY OAS changes (21d-change corr 0.67) more than its level (0.40). "
            "See docs/regime_model_tuning_guide.md."
        ),
    )
    HMM_ENSEMBLE_SEEDS: list[int] = Field(
        default_factory=lambda: [42, 1, 2],
        description=(
            "Random seeds of the HMM fit ensemble behind the calibrated risk-on (HMM_REGIME_CALIBRATION_ENABLED). "
            "One fit per (seed, window in HMM_ENSEMBLE_WINDOW_DAYS); the calibrated risk-on is the mean over the "
            "fits whose reading is usable, and needs a majority of them (fewer = no reading). One fit's risk-on "
            "moved by a median 0.33 across seeds/windows on the same day (2026-11-23 study). "
            "[42] with HMM_ENSEMBLE_WINDOW_DAYS=[504] is the single fit used before 2026-11-23. "
            "See docs/regime_model_tuning_guide.md."
        ),
    )
    HMM_ENSEMBLE_WINDOW_DAYS: list[int] = Field(
        default_factory=lambda: [504, 730],
        description=(
            "Training windows (calendar days of SPY/macro history up to the reading) of the HMM fit ensemble; "
            "see HMM_ENSEMBLE_SEEDS. Each must be >= 200. A window longer than the pipeline's SPY bars "
            "(BARS_BACKFILL_DAYS) is topped up from the HistoricalStore; without that history its fits are "
            "excluded from the mean rather than fitted on less data."
        ),
    )
    HMM_INFLATION_FEATURE_ENABLED: bool = Field(
        default=False,
        description="Whether to include 10-Year Breakeven Inflation Rate (T10YIE) in the HMM feature matrix. Default OFF (operator, 2026-11-21, an exception to features-ship-on): the paper-rules re-run with this input on scored every HMM variant lower and none beat no regime input (docs/signals/regime_multiplier.md).",
    )
    HMM_VOL_TERM_SPREAD_FEATURE_ENABLED: bool = Field(
        default=False,
        description="Whether to include 20D-60D volatility term structure spread in the HMM feature matrix. Default OFF (operator, 2026-11-21, an exception to features-ship-on): the paper-rules re-run with this input on scored every HMM variant lower and none beat no regime input (docs/signals/regime_multiplier.md).",
    )
    HMM_STANDARDIZE_FEATURES_ENABLED: bool = Field(
        default=False,
        description="Whether to causally rolling-z-score standardize the HMM feature matrix (252d rolling window, min_periods=20) before fitting, on top of HMMRegimeDetector's own full-sample scaling. Stays off by default (the one exception to features-ship-on, 2026-11-21): HMM_REGIME_CALIBRATION_ENABLED refuses standardized features (tier tolerances are raw vol / VIX units), so turning this on makes the calibrated risk-on None every cycle and sizes every BUY to 0.",
    )
    HMM_N_INITS: int = Field(
        default=1,
        description="Number of random-restart EM fits per HMM refit; the best-scoring fit (by in-sample log-likelihood) is kept. Higher values reduce sensitivity to poor EM local optima at the cost of proportionally more compute per refit.",
    )
    # Calibrated HMM regime measure (regime/hmm_regime.py::calibrated_regime,
    # wired in macro_engine.py::compute_hmm_risk_on_probability; plan
    # .claude/regime_adaptive_pr_a_calibrated_hmm_walkthrough.md). Computed
    # once at the source, so all four consumers of hmm_risk_on_probability
    # (the regime sizing multiplier, the RISK ON downgrade, the RECESSION
    # kill-switch agreement and the risk gate's hmm_regime BUY veto) switch
    # together. On by default since 2026-11-21 (operator: features ship on).
    # The master flag is a DANGEROUS_KEYS member (settings_keysets.py).
    HMM_REGIME_CALIBRATION_ENABLED: bool = Field(
        default=True,
        description=(
            "When True, the HMM risk-on probability every consumer reads "
            "(MacroEconomicDTO.hmm_risk_on_probability: the regime sizing multiplier, the "
            "RISK ON->NEUTRAL downgrade, the RECESSION kill-switch agreement and the risk "
            "gate's hmm_regime BUY veto) becomes the calibrated measure: states labelled by "
            "the fitted MEANS of realized_vol_20d and vix_level (not by variance), a "
            "forward-only (filtered) pass tempered by HMM_CALIBRATION_TEMPERATURE with "
            "HMM_CALIBRATION_TRANSITION_FLOOR mixed into the transition matrix, averaged "
            "over the last HMM_CALIBRATION_SMOOTHING_SESSIONS completed sessions (today's "
            "partial bar is dropped before the 16:00 ET close), and "
            "risk_on = 1 - (HMM_SIDEWAYS_RISK_WEIGHT * P(sideways) + P(bear)). Ambiguous "
            "labels (vol and VIX orderings disagree) give None: sizing goes to 0. The raw "
            "P(bull) is kept as raw_risk_on_probability and in "
            "OUTPUT_DIR/hmm_regime_calibration.json. True by default since 2026-11-21. When False, the raw "
            "P(bull) is used unchanged and no file is written."
        ),
    )
    HMM_CALIBRATION_TEMPERATURE: float = Field(
        default=20.0,
        description=(
            "Temperature T (>= 1.0) for the calibrated HMM measure: each row's emission "
            "log-likelihood is divided by T before the forward pass. The HMM scores every "
            "day as independent evidence, but four of its five features are persistent "
            "levels (lag-1 autocorrelation 0.90-0.996: VIX, credit spread, 20d vol, yield "
            "curve), so one day counts as roughly (1+rho)/(1-rho) = 20-450 independent "
            "draws and the posteriors saturate (P(bull) 1.6e-87 on 2026-11-23). 20 (since "
            "2026-11-25; 64 on 11-23..11-25) is the cell paper_rules_family validated V3X at "
            "(its calibration test passed at T=20,k=1 with the 0.03 floor; 64 was never tested) "
            "(docs/regime_model_tuning_guide.md). 1.0 = no tempering. Used only when "
            "HMM_REGIME_CALIBRATION_ENABLED is True."
        ),
    )
    HMM_CALIBRATION_TRANSITION_FLOOR: float = Field(
        default=0.03,
        description=(
            "Transition floor eps (0..0.5) for the calibrated HMM measure: the forward pass "
            "uses A' = (1 - eps) * A + eps / n_states instead of the fitted transition matrix "
            "A (a local copy; the fit is unchanged). The fit leaves some exits near 0, which "
            "makes states absorbing: once the filter commits, no amount of emission "
            "tempering moves it. 0.03 (since 2026-11-23) gives every exit at least 1% per "
            "session. 0 = the fitted matrix. Used only when HMM_REGIME_CALIBRATION_ENABLED is "
            "True."
        ),
    )
    HMM_CALIBRATION_SMOOTHING_SESSIONS: int = Field(
        default=1,
        description=(
            "Number k (1..20) of most recent completed sessions whose FILTERED (forward-only, "
            "no lookahead) HMM posteriors are averaged for the calibrated measure, so a "
            "one-day flip moves the reading by at most 1/k. 1 = the last session only. Used "
            "only when HMM_REGIME_CALIBRATION_ENABLED is True."
        ),
    )
    HMM_SIDEWAYS_RISK_WEIGHT: float = Field(
        default=0.5,
        description=(
            "Weight w (0..1) of the 'sideways' state in the calibrated HMM risk score: "
            "risk = w * P(sideways) + P(bear), risk_on = 1 - risk. 0 makes the measure "
            "bear-only (a calm sideways market is fully risk-on); 1 treats sideways like "
            "bear (today's 1 - P(bull) shape). Used only when HMM_REGIME_CALIBRATION_ENABLED "
            "is True."
        ),
    )
    KILLSWITCH_VIX_THRESHOLD_AGREED: float = Field(
        default=25.0,
        description="Lowered VIX threshold for kill switch activation when rules-based regime is RECESSION and HMM confirms risk-off.",
    )
    KILLSWITCH_SAHM_THRESHOLD_AGREED: float = Field(
        default=0.30,
        description="Lowered Sahm rule threshold for kill switch activation when rules-based regime is RECESSION and HMM confirms risk-off.",
    )

    # --- Kill switch (execution/kill_switch.py) ---
    # When True and the kill switch fires, a CRITICAL reminder is logged to flatten
    # open positions manually. Automatic flattening is a future extension.
    FLATTEN_ON_KILL: bool = Field(
        default=False,
        description="Log CRITICAL position-flatten reminder when kill switch activates.",
    )

    # --- Observability / alerts (observability/alerts.py, gui/panels/observability.py) ---
    DISCORD_WEBHOOK_URL: Optional[str] = Field(
        default=None,
        description="Discord incoming-webhook URL for alert dispatch.",
    )
    SLACK_WEBHOOK_URL: Optional[str] = Field(
        default=None,
        description="Slack incoming-webhook URL for alert dispatch.",
    )
    ALERT_FILE_PATH: Optional[str] = Field(
        default=None,
        description="Absolute path for JSON-lines alert log file. None = disabled.",
    )
    ALERT_EMAIL_FROM: Optional[str] = Field(default=None, description="SMTP sender address.")
    ALERT_EMAIL_TO: Optional[str] = Field(
        default=None,
        description="Comma-separated recipient addresses for email alerts.",
    )
    ALERT_SMTP_HOST: Optional[str] = Field(default=None, description="SMTP server hostname.")
    ALERT_SMTP_PORT: int = Field(default=587, description="SMTP server port (587=STARTTLS).")
    ALERT_SMTP_USER: Optional[str] = Field(default=None, description="SMTP authentication username.")
    ALERT_SMTP_PASSWORD: Optional[str] = Field(default=None, description="SMTP authentication password.")
    ALERT_DEDUP_WINDOW_SECONDS: int = Field(
        default=900,
        description=(
            "TTL (seconds) for observability.alerts.send_alert()'s optional "
            "dedup_key suppression window. 900s (15 min) is chosen to be long "
            "enough to absorb a tight retry/poll loop or a condition that "
            "re-evaluates every pipeline cycle (an alert storm) while still "
            "short enough that a genuinely new occurrence of the same "
            "condition is re-surfaced well within a single trading session. "
            "Only applies to callers that opt in via dedup_key; omitting it "
            "reproduces the pre-dedup always-fires behavior exactly."
        ),
    )
    # Optional deep-link URL (e.g. "http://localhost:8501") appended to each
    # watch-rule notification body so the operator can jump straight to the
    # dashboard (main._run_cycle -> watch_engine.dispatch_watch_alerts). Never
    # a secret -- see watch_engine.dispatch_watch_alerts's own docstring.
    NTFY_DASHBOARD_URL: Optional[str] = Field(
        default=None,
        description=(
            "Deep-link URL appended to watch-rule ntfy notifications so the "
            "operator can jump to the dashboard. None = link omitted."
        ),
    )
    # --- alerting_mcp/notifier.py (the standalone MCP push-notifier) --------
    # These are read via settings.settings.X inside alerting_mcp/notifier.py,
    # which is a separate subsystem from observability/alerts.py above (note
    # the distinct ALERT_EMAIL_SMTP_* names vs. ALERT_SMTP_* used by
    # observability/alerts.py). The notifier used to read these via a bare
    # os.getenv() call -- the same "pydantic-settings loads .env into Settings
    # only, never into the real process environment" bug class documented
    # throughout CLAUDE.md for EDGAR/etc. -- and was fixed to
    # import the real settings singleton like every other subsystem here.
    ALERT_NTFY_TOPIC: Optional[str] = Field(
        default=None,
        description="ntfy.sh topic for alerting_mcp push notifications. Unset = ntfy channel disabled.",
    )
    ALERT_EMAIL_SMTP_HOST: Optional[str] = Field(
        default=None,
        description="SMTP hostname for alerting_mcp email alerts (e.g. smtp.gmail.com).",
    )
    ALERT_EMAIL_SMTP_PORT: int = Field(
        default=587,
        description="SMTP port for alerting_mcp email alerts (587 = STARTTLS).",
    )
    ALERT_EMAIL_SMTP_PASSWORD: Optional[str] = Field(
        default=None,
        description="SMTP app-password for alerting_mcp email alerts. Secret; unset = email channel disabled.",
    )
    ALERT_SLACK_WEBHOOK_URL: Optional[str] = Field(
        default=None,
        description="Slack incoming-webhook URL for alerting_mcp Slack alerts. Secret; unset = Slack channel disabled.",
    )
    ALERT_CHANNELS: Optional[str] = Field(
        default=None,
        description="Comma-separated active alerting_mcp channels (e.g. 'ntfy,email,slack'). Unset defaults to 'ntfy'.",
    )
    # ISO date string (YYYY-MM-DD) recording when paper trading began.
    # Used by scripts/preflight_check.py to verify >= 90 days of paper history.
    PAPER_TRADING_START_DATE: Optional[str] = Field(
        default=None,
        description="ISO date (YYYY-MM-DD) when paper trading began. Required by preflight check.",
    )

    # ISO date string (YYYY-MM-DD) recording when FRED_API_KEY was last rotated.
    # Used by scripts/preflight_check.py::check_key_rotation_recent to surface a
    # warning when the key has not been rotated within the recommended 90-day window.
    # Set this whenever you generate a new key at:
    #   https://fred.stlouisfed.org/docs/api/api_key.html
    # Advisory-only operators still benefit from rotating the FRED key to limit
    # blast radius if the key leaks from logs or shared .env files.
    FRED_KEY_ROTATED_DATE: Optional[str] = Field(
        default=None,
        description=(
            "ISO date (YYYY-MM-DD) when FRED_API_KEY was last rotated. "
            "Set after generating a new key to keep the rotation reminder current. "
            "Unset = key-age check skipped (warning-level PASS, not blocking)."
        ),
    )
    # --- Financial constants ---
    RISK_FREE_RATE: float = Field(
        default=0.045,
        description="The annualized risk-free interest rate benchmark (e.g. 0.045 for 4.5%) used across valuation, Sharpe ratios, and options pricing.",
    )
    MARKET_RISK_PREMIUM: float = Field(
        default=0.055,
        description="Expected equity market risk premium over the risk-free rate used for discount rates and CAPM calculations.",
    )
    REQUIRED_RETURN_RATE: float = Field(
        default=0.08,
        description="Minimum acceptable rate of return (hurdle rate) for evaluating security and investment prospects.",
    )
    MAX_PORTFOLIO_HEAT: float = Field(
        default=0.06,
        description="Maximum fraction of portfolio equity permitted to be at risk across all open trades simultaneously.",
    )

    # --- Position sizing (sizing/kelly.py, sizing/vol_target.py) ---
    KELLY_FRACTION: float = Field(
        default=0.5,
        description="Fractional Kelly sizing multiplier (e.g. 0.5 for half-Kelly) applied to reduce volatility and avoid overbetting.",
    )
    KELLY_CAP: float = Field(
        default=0.20,
        description="Upper ceiling on raw unconstrained Kelly position weight (e.g. 0.20 for 20% of capital) for any single asset.",
    )
    VOL_TARGET: float = Field(
        default=0.10,
        description="Annualized target portfolio volatility (e.g. 0.10 for 10%) used for inverse-volatility fallback sizing.",
    )
    MAX_LEVERAGE: float = Field(
        default=2.0,
        description="Maximum portfolio leverage ratio permissible under volatility targeting and leveraged position sizing.",
    )
    # Hard ceiling on any single-name position weight, applied as a final clamp
    # in StrategyEngine._calculate_kelly_sizing regardless of sizing path (Kelly
    # or volatility-target fallback). Chosen as the middle ground between the
    # old score-bracket system's hard 25% cap and the new vol-target fallback's
    # uncapped-up-to-MAX_LEVERAGE (2.0x) behavior: 1.0 = up to 100% of capital
    # in one name, but no added leverage on top of full allocation.
    MAX_POSITION_WEIGHT: float = Field(
        default=1.0,
        description="Hard ceiling on any single-name position weight, applied as a final clamp in StrategyEngine._calculate_kelly_sizing.",
    )

    # --- Portfolio-level gross exposure cap (sizing/position_sizer.py) ---
    # Applied ACROSS a cycle's whole universe (after every name's own
    # MAX_POSITION_WEIGHT clamp), on top of -- not instead of -- the per-name
    # ceiling above. Uses apply_portfolio_gross_cap(): the risk-aware
    # portfolio_vol_target path when a covariance matrix is supplied, else a
    # sum-of-|weight| gross-exposure fallback.
    # Calibrated to 2.0 (200% gross exposure ceiling, matching standard Reg-T
    # margin and institutional 130/30 - 2x leverage boundaries). In advisory
    # mode (5% max per name across 20 symbols = 1.0x), this is non-binding;
    # in execution mode with high Kelly allocations across >8 concurrent names,
    # it applies a uniform scalar reducing leverage to 2.0x while preserving
    # relative cross-sectional signal conviction.
    MAX_PORTFOLIO_GROSS: float = Field(
        default=2.0,
        description="Portfolio-level gross exposure cap across the cycle universe (after per-name clamps), preserving relative cross-sectional conviction.",
    )

    # --- Cap-aware escalation (sizing/position_sizer.py + sizing/cap_audit_store.py) ---
    # Opt-in (default False): a name that binds the same hard sizing ceiling
    # for >= SIZING_CAP_ESCALATION_THRESHOLD_CYCLES consecutive cycles gets
    # its weight further scaled by SIZING_CAP_ESCALATION_FACTOR. Disabled by
    # default so existing deployments see no behavior change until an
    # operator explicitly enables it.
    SIZING_CAP_ESCALATION_ENABLED: bool = Field(
        default=True,
        description="Default on since 2026-11-21: reduces position weight when an asset repeatedly binds the hard sizing ceiling for consecutive cycles (per-name ceilings only: the cycle-wide portfolio gross scalar does not count). Once applied it stays applied while the name's own ceiling still binds, and is released on the first cycle it does not.",
    )
    SIZING_CAP_ESCALATION_THRESHOLD_CYCLES: int = Field(
        default=5,
        description="Number of consecutive cycles binding the sizing cap before escalation haircut applies.",
    )
    SIZING_CAP_ESCALATION_FACTOR: float = Field(
        default=0.5,
        description="Haircut scalar applied to sizing weight for an asset under active cap-escalation penalty.",
    )

    # --- Cap-event audit + alerting (sizing/cap_audit_store.py) ---
    # Durable log of every cycle's capping events, independent of the
    # in-memory dashboard_df. Best-effort write (see RunHistoryStore
    # precedent): a DB failure only logs a warning, never blocks a run.
    SIZING_CAP_AUDIT_ENABLED: bool = Field(
        default=True,
        description="Enables durable database logging of every cycle's position capping events to SQLite/Postgres.",
    )
    # Opt-in (default False): KELLY_CAP binding is a routine, expected event
    # for an established aggregate-Kelly book, not itself a new risk signal --
    # an unconditional alert here would start emitting brand-new WARNING
    # console/file log lines for every EXISTING deployment the moment this
    # ships, regardless of whether the operator wants sizing-cap alerting at
    # all (the console/file channels in observability.alerts.send_alert are
    # always-on, independent of whether discord/slack/email are configured).
    # Mirrors this repo's convention for new default-off behavior toggles
    # (FORECAST_SKILL_WEIGHTING_ENABLED, GRAVITY_AI_RUNNER_ENABLED, etc.).
    SIZING_CAP_ALERT_ENABLED: bool = Field(
        default=True,
        description="Default on since 2026-11-21: fires alert notifications when the fraction of capped names in a cycle exceeds threshold.",
    )
    # Fires observability.alerts.send_alert("WARNING", ...) -- the platform's
    # unified multi-channel dispatcher (console/file always-on, plus
    # discord/slack/email when configured; NOT the separate legacy
    # ALERT_WEBHOOK_URL POST, which is order_manager.py's reconciliation-drift-
    # specific mechanism) -- when SIZING_CAP_ALERT_ENABLED is True AND the
    # fraction of names capped in one cycle meets or exceeds this threshold.
    SIZING_CAP_ALERT_THRESHOLD_PCT: float = Field(
        default=0.30,
        description="Fraction of universe names binding sizing caps in one cycle required to trigger sizing-cap alert.",
    )

    # --- Symbol rating history (rating/symbol_rating.py, rating/symbol_rating_store.py) ---
    # Durable per-symbol GOOD/BAD rating history, built on top of the
    # existing per-cycle final_score / Action Signal. Diagnostic-only by
    # default -- mirrors SIZING_CAP_AUDIT_ENABLED -- no symbol is ever
    # excluded from tracking/buying by this flag alone.
    SYMBOL_RATING_ENABLED: bool = Field(
        default=True,
        description="Tracks durable per-symbol GOOD/BAD rating history based on per-cycle final scores.",
    )
    # A symbol's final_score below this is classified BAD this cycle.
    # Matches strategy_engine.py's own RISK REDUCE cutoff -- the existing
    # single source of truth for "this score is bad", not a fresh
    # independent threshold.
    SYMBOL_RATING_BAD_SCORE_THRESHOLD: float = Field(
        default=35.0,
        description="Final composite score cutoff below which a ticker is rated BAD for the cycle.",
    )
    # Opt-in (default False): when True, a non-held symbol rated BAD for
    # SYMBOL_RATING_DROP_THRESHOLD_CYCLES consecutive cycles is subtracted
    # from the resolved tracked universe (data/portfolio_sync.py::resolve_universe,
    # pipeline/advisory_inputs.py::build_universe) -- stops being fetched, scored, or bought.
    # Defaults False like every other live-trading-behavior flag in this
    # codebase (e.g. SIZING_CAP_ESCALATION_ENABLED)
    # so nothing changes silently on a git pull for a live capital account.
    # A currently-held position is NEVER excluded regardless of this flag --
    # see rating/symbol_rating.py::should_exclude.
    SYMBOL_RATING_AUTO_DROP_ENABLED: bool = Field(
        default=True,  # ships on (operator policy 2026-11-21)
        description="On by default: automatically subtracts persistently BAD-rated unheld symbols from the resolved tracked universe.",
    )
    # Consecutive BAD-rated cycles (non-held symbols only) before auto-drop,
    # when SYMBOL_RATING_AUTO_DROP_ENABLED is True. Mirrors
    # SIZING_CAP_ESCALATION_THRESHOLD_CYCLES's default.
    SYMBOL_RATING_DROP_THRESHOLD_CYCLES: int = Field(
        default=5,
        description="Consecutive BAD-rated cycles required for an unheld symbol to be auto-dropped from tracking.",
    )

    # --- Runtime / IO ---
    LOCAL_DATA_ROOT: Path = Field(
        default=Path.home() / ".stockpy_local",
        description=(
            "Machine-global root for ALL locally-generated model/data artifacts "
            "(trained models, SQLite DBs, caches, logs) -- lives OUTSIDE every "
            "git worktree/checkout on purpose. This repo runs many worktrees "
            "simultaneously; untracked files are worktree-local in git, so a "
            "model trained in one worktree was previously invisible from every "
            "other one even though nothing was deleted. Every worktree/checkout "
            "on this machine reads/writes the SAME physical files here with zero "
            "per-worktree .env setup. Override via the LOCAL_DATA_ROOT env var "
            "to relocate to an external drive/NAS/cloud-synced folder. "
            "OUTPUT_DIR and every other LOCAL_DATA_ROOT-relative module constant "
            "derive their default from this value -- see "
            "docs/architecture/data-layer.md."
        ),
    )
    OUTPUT_DIR: Optional[Path] = Field(
        default=None,
        description="Directory for generated reports. Defaults to <LOCAL_DATA_ROOT>/output when unset.",
    )
    NO_VENV_REEXEC: bool = Field(
        default=False,
        description=(
            "Opt-out flag for scripts/_bootstrap.py: when True, suppresses "
            "automatic re-execution under .venv's interpreter when invoked under "
            "an external Python environment. NOTE: the LIVE read of this flag "
            "(scripts/_bootstrap.py's bootstrap()) is necessarily a raw "
            "os.environ.get('NO_VENV_REEXEC'), never settings.settings.X -- it "
            "runs BEFORE settings.py can safely be imported (it is the code "
            "deciding whether to re-exec under .venv in the first place), same "
            "category as main_orchestrator.py's own top-of-file "
            "reexec guards. This field's declaration here exists for GUI/docs "
            "visibility only. tests/test_measure_settings_census.py's "
            "TestFormDOsEnvironIsFullyAllowlisted is the enforcement mechanism "
            "keeping this the only os.environ bypass of its kind, alongside "
            "GCLOUD_BIN below."
        ),
    )
    DEFAULT_TICKERS: list[str] = Field(
        default_factory=lambda: ["AAPL", "MSFT", "JNJ", "AGNC"],
        description="Default baseline stock universe tracked and analyzed when no other watchlist or held positions are discovered.",
    )
    SYNC_WATCHLIST_FILES: Optional[str] = Field(
        default=None,
        description=(
            "Colon-separated paths (shell PATH convention) to additional "
            "plain-text watchlist files (one ticker per line, '#' = comment) "
            "consumed by data.portfolio_sync.build_sync_report(). Missing "
            "files are tolerated silently. See data/portfolio_sync.py's "
            "Portfolio & Watchlist Synchronization docs for the full union."
        ),
    )
    CORS_ALLOWED_ORIGINS: list[str] = Field(
        # http://localhost:3000 is the classic CRA/Node dev-server convention;
        # the 5173 pair (both host spellings, since browsers treat localhost
        # and 127.0.0.1 as distinct origins) is Vite's default port, used by
        # webapp/ (the Pilots PWA, api/pilots_api.py's consumer) — without
        # these, `npm run dev` + `uvicorn api.pilots_api:app` fails CORS on a
        # fresh clone with zero .env configuration.
        default_factory=lambda: [
            "http://localhost:3000",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ],
        description=(
            "Allowed browser origins for the read-only State API / Pilots API "
            "CORS policy. JSON array in .env, e.g. "
            '["http://localhost:3000", "https://app.example.com"].'
        ),
    )
    LOG_LEVEL: str = Field(
        default="INFO",
        description="Global system logging verbosity level (DEBUG, INFO, WARNING, ERROR, CRITICAL).",
    )
    # Number of worker threads for the per-symbol advisory loop in AdvisoryOverlayStep.
    # Each engine.advisory.evaluate() call is independent (per-call engine
    # construction, read-only shared inputs), so the loop parallelizes safely.
    # The win is mostly network I/O (per-symbol quote fetch) plus native-compute
    # sections (numpy/pandas/statsmodels/arch release the GIL). Concurrent
    # HistoricalStore fundamentals writes are serialized by its busy_timeout.
    # Set to 1 to force the original sequential, fully-deterministic path.
    ADVISORY_MAX_CONCURRENCY: int = Field(
        default=8,
        description=(
            "Worker-thread count for the per-symbol advisory loop in "
            "AdvisoryOverlayStep. 1 = sequential (original behavior). Results are "
            "always reassembled in deterministic symbol order regardless of value."
        ),
    )
    # Number of worker threads for the per-ticker forecasting loop in
    # main_orchestrator.run_pipeline(). Each ForecastingEngine.generate_forecast()
    # call fits models on local arrays and returns a dict — the engine is stateless
    # across tickers, so the loop parallelizes safely. The win is native-compute
    # sections (numpy/pandas/statsmodels/arch/keras release the GIL). Each ticker's
    # try/except Monte-Carlo fallback still isolates per-ticker failures.
    # Set to 1 to force the original sequential, fully-deterministic path.
    FORECAST_MAX_CONCURRENCY: int = Field(
        default=8,
        description=(
            "Worker-thread count for the per-ticker forecasting loop in "
            "main_orchestrator.run_pipeline(). 1 = sequential (original behavior). "
            "Results are always reassembled deterministically by symbol regardless "
            "of value."
        ),
    )
    FORECAST_USE_GARCH_SIGMA: bool = Field(
        default=True,
        description=(
            "Use the GJR-GARCH(1,1) volatility estimate (annualized, converted to "
            "daily via /sqrt(252)) as the Monte Carlo sigma instead of naive "
            "historical stdev. False restores the pre-GARCH log-return-std behavior."
        ),
    )
    FORECAST_PROPHET_WEIGHT: float = Field(
        default=0.0,
        description=(
            "Weight given to the Prophet 30-day forecast when blending it into the "
            "static ensemble at the 30-day horizon: final = base*(1-w) + prophet*w. "
            "0.0 disables Prophet's influence on the blend. Default 0.0 since "
            "2026-11-25 (was 0.25): on the live ledger (3,237 matured 30-day "
            "forecasts, 399 symbols, Jul-Nov 2026) Prophet's mean |log error| was "
            "1.41x the naive price-stays-flat forecast's, significantly worse "
            "(Diebold-Mariano p~0.001). Prophet still runs and is still recorded "
            "to the ledger, so its skill keeps being measured; see "
            "docs/known_issues/forecast_scoring_dividend_readjustment_2026_11.md."
        ),
    )
    FORECAST_MC_RANDOM_SEED: Optional[int] = Field(
        default=42,
        description=(
            "Seed for the Student-t Monte Carlo shadow's np.random.default_rng() "
            "(monte_carlo_t, measurement only). The Gaussian run_monte_carlo is "
            "closed-form since 2026-12 and draws no random numbers, so this seed "
            "no longer affects MC_Target/MC_Lower/MC_Upper. History: "
            "the codebase's seeded-model determinism convention -- previously the "
            "Monte Carlo path used the unseeded global np.random.normal, so "
            "MC_Target/MC_Lower/MC_Upper wobbled run-to-run by roughly "
            "sigma*sqrt(T)/sqrt(simulations) even against identical input data "
            "(see docs/known_issues/forecast_ito_double_correction_and_horizon_"
            "units.md). None restores fully non-deterministic sampling."
        ),
    )
    FORECAST_CLAMP_SIGMA_K: float = Field(
        default=4.0,
        description=(
            "Forecasting rebuild F2 clamp. A component model whose implied "
            "log-return |ln(model_price / last_close)| exceeds "
            "k * sigma_daily * sqrt(h) is dropped from that symbol/horizon's "
            "blend for the cycle (never replaced with a made-up value; the "
            "remaining models renormalize). sigma_daily is the same GJR-GARCH "
            "term-structure vol the Monte Carlo model uses (annualized / "
            "sqrt(252)); h is the horizon in trading days. When no GARCH sigma "
            "is available for a symbol the clamp is skipped for it. The raw "
            "model row is still recorded for scoring. <= 0 disables the clamp."
        ),
    )
    FORECAST_INPUT_PRICE_TOLERANCE: float = Field(
        default=0.05,
        description=(
            "Forecasting rebuild F2 input-price check. A component model whose "
            "starting/anchor price differs from the symbol's last close (the "
            "last Close of the price history it was given) by more than this "
            "fraction is dropped from the blend for the cycle. Catches the "
            "2026-08-14 class of bug (Monte Carlo seeded at ~$100 for ~$20 "
            "symbols). In practice only Monte Carlo can trip it: its anchor is "
            "the row's current price, while ARIMA/Holt-Winters/Prophet "
            "are anchored on that same history. <= 0 disables the check."
        ),
    )
    FORECAST_NAIVE_GATE_ENABLED: bool = Field(
        default=True,
        description=(
            "Forecasting rebuild F3. When True, each published Forecast_{h} "
            "is the NAIVE-GATED blend: only component models that beat the "
            "naive (price-stays-flat) forecast on rolling median |log error| by "
            "at least FORECAST_NAIVE_GATE_MIN_IMPROVEMENT, with at least "
            "FORECAST_NAIVE_GATE_MIN_OBS non-overlapping scored outcomes (n_eff) for that "
            "symbol and horizon (over FORECAST_SKILL_WINDOW_DAYS, using only "
            "outcomes that matured before the forecast), weighted by inverse "
            "median |log error|. If no model qualifies, the published value is "
            "naive (the current price) and Forecast_{h}_Is_Fallback / "
            "Forecast_{h}_Gated_Naive are True, so forecast_alignment scores it "
            "neutral. Only applies where a ForecastTracker is attached (the "
            "daemon pipeline and the advisory path). Default True since 2026-11-21 (operator: features ship on). When False "
            "the gated forecast is computed and recorded to forecast_errors as "
            "the shadow model 'gated_blend' only; the published forecast and "
            "every decision are unchanged. Compare with "
            "`python scripts/forecast_skill_report.py --gate` before enabling."
        ),
    )
    FORECAST_NAIVE_GATE_MIN_IMPROVEMENT: float = Field(
        default=0.005,
        description=(
            "Forecasting rebuild F3 naive gate: a model is admitted only if its "
            "median |log error| is <= naive's median * (1 - this) on the same "
            "scored days (0.005 = at least 0.5% relative improvement)."
        ),
    )
    FORECAST_NAIVE_GATE_MIN_OBS: int = Field(
        default=60,
        description=(
            "Forecasting rebuild F3 naive gate: minimum NON-overlapping scored "
            "outcomes (n_eff: forecast days at least horizon_days business days "
            "apart, one row per US/Eastern day, paired with naive) a model needs "
            "for a symbol and horizon before it can be admitted. Daily rows of an "
            "h-day forecast share h-1 of their h days, so they are not counted "
            "as independent (2026-11-19 review, finding 12). One new outcome "
            "completes at most every horizon_days trading days, so the default 60 needs about "
            "600 trading days of matured forecasts at h=10 and 1,800 at h=30: on a "
            "young ledger the gate admits nothing and publishes naive. "
            "`scripts/forecast_skill_report.py --gate` prints a 'gate lock' line "
            "per horizon with the best n_eff and the earliest possible admission."
        ),
    )
    FORECAST_NAIVE_GATE_MAX_P_VALUE: float = Field(
        default=0.05,
        ge=0.0,
        le=1.0,
        description=(
            "Naive gate significance test (2026-12): besides the 0.5% margin, a "
            "model's lower mean |log error| must be unlikely to be luck. One-sided "
            "Diebold-Mariano type test, robust to overlapping outcomes and "
            "volatility clustering; its p-value must be <= this divided by the "
            "number of models tested for that symbol and horizon. 1.0 turns the "
            "test off and restores the margin-only rule; 0 admits nothing."
        ),
    )
    FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "Forecasting rebuild F3 naive gate: shrink the inverse-median-|log "
            "error| weights of the admitted models toward equal weights, "
            "w_i = lam/k + (1-lam) * inv_i/sum(inv) over the k admitted models "
            "that produced a forecast (0 = pure inverse-error weights, 1 = equal "
            "weights; a single admitted model is unaffected). The forecast "
            "combination puzzle: estimated combination weights are noisy and "
            "simple/equal weights are hard to beat (Claeskens et al. 2016, "
            "'The forecast combination puzzle'). Ships on at 0.5 per the "
            "default-value policy."
        ),
    )
    FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED: bool = Field(
        default=True,
        description=(
            "When True (default), ForecastTracker.update_actuals looks up each "
            "pending forecast's own due date's close (the US/Eastern day of "
            "forecast_ts + horizon_days business days, scored only once that "
            "day is complete) via a lazily-imported data.historical_store."
            "HistoricalStore instead of stamping every overdue row with today's "
            "price -- see F5 in docs/known_issues/forecast_ito_double_correction_"
            "and_horizon_units.md (a backlog of several pending rows previously "
            "actualized against whatever price happened to be current on the "
            "call that finally caught up with them, not the price on each row's "
            "own due date). A row whose own due-date close can't be resolved "
            "stays pending and is retried next cycle -- it is never stamped "
            "with a later or in-progress price (CONSTRAINT #4/#6). False "
            "restores the exact pre-fix behavior (every due row stamped with "
            "the passed-in price) -- set by the test suite's own conftest.py "
            "autouse fixture so a bare unit test's ForecastTracker never "
            "reaches a live HistoricalStore/network path just by calling "
            "update_actuals; a test that wants to exercise the real lookup "
            "explicitly re-enables it."
        ),
    )
    FORECAST_MODEL_PERSISTENCE_ENABLED: bool = Field(
        default=True,  # ships on (operator policy 2026-11-21)
        description=(
            "On by default: persist the trained Prophet model to disk per ticker "
            "(forecasting/model_persistence.py) "
            "instead of retraining from scratch every cycle. Split train from "
            "inference the same way regime/hmm_regime.py's HMMRegimeDetector does: "
            "a fresh model is fit only when no cached artifact exists for the "
            "ticker or it is older than FORECAST_MODEL_RETRAIN_DAYS; otherwise the "
            "cached model is loaded and only inference (predict) runs. "
            "Behavior-preserving BETWEEN retrains (same fitted weights -> same "
            "forecast for repeated calls); only changes WHEN a fit happens. "
            "When False every call retrains from scratch, matching "
            "pre-persistence behavior exactly. Requires Prophet to be installed; a "
            "missing library or a corrupt/unreadable cached artifact degrades to a "
            "fresh fit (never raises)."
        ),
    )
    FORECAST_MODEL_RETRAIN_DAYS: int = Field(
        default=7,
        description=(
            "Days a persisted Prophet model artifact remains valid before "
            "the next generate_forecast() call for that ticker triggers a fresh fit "
            "(mirrors regime/hmm_regime.py's HMMRegimeDetector(retrain_freq_days=7) "
            "convention). Only consulted when FORECAST_MODEL_PERSISTENCE_ENABLED=True."
        ),
    )

    # --- Strategy validation harness OOS gate (validation/harness.py) ---
    VALIDATION_HARNESS_OOS_GATE_ENABLED: bool = Field(
        default=False,
        description=(
            "Opt-in fix for StrategyValidationHarness's deployability gate. Two "
            "related integrity gaps: (1) report.sharpe/max_dd/sortino/calmar/"
            "hit_rate/avg_trade_pct/turnover were computed from "
            "self.strategy_fn(X, y, X, y) -- a 'test' set IDENTICAL to the "
            "training set, i.e. an IN-SAMPLE number feeding the 'net-of-cost "
            "Sharpe > 0.5' / 'MaxDD < 30%' deployability criteria -- while only "
            "PBO/DSR were genuinely out-of-sample (via CombinatorialPurgedCV). "
            "(2) CombinatorialPurgedCV's own DSR/PBO Sharpes were computed on "
            "GROSS (cost-free) returns even though the in-sample Sharpe/MaxDD "
            "leg applied _apply_cost_model's turnover-scaled cost -- an "
            "inconsistent cost basis between the two gate legs. When True, "
            "run_cpcv_evaluation applies the same turnover-scaled cost model to "
            "every CPCV path's train/test returns before any Sharpe/PBO/DSR/"
            "drawdown statistic is computed from them, and the harness's "
            "reported sharpe/max_dd/sortino/calmar/hit_rate/avg_trade_pct/"
            "turnover become the MEAN of each metric computed independently on "
            "every CPCV path's own genuinely held-out (purged+embargoed) OOS "
            "returns for the DSR-selected strategy, instead of the full-sample "
            "in-sample fit -- see run_cpcv_evaluation's docstring for why this "
            "is a per-path mean rather than one concatenated equity curve "
            "(CPCV's combinatorial test blocks are deliberately reused across "
            "paths). equity_curve/benchmark_curve/macro_benchmark_curve are "
            "UNCHANGED either way (still the full-sample series) -- a single "
            "non-overlapping OOS equity curve needs the AFML CPCV backtest-"
            "path-recombination algorithm, not implemented here (a real, "
            "separate follow-up, not silently faked). False (the default) "
            "reproduces pre-existing behavior exactly: every currently-recorded "
            "docs/VALIDATION_STRATEGY_FIX_LOG.md PBO/DSR/Sharpe/MaxDD baseline "
            "for the registered STRATEGY_REGISTRY fleet was measured with this "
            "flag off, and this sandboxed dev/CI environment has no live-market "
            "network access to re-verify the fleet against the corrected "
            "numbers -- flipping this on requires re-running "
            "scripts/refresh_validations.py against live data and updating that "
            "log, exactly like this codebase's other opt-in correctness levers."
        ),
    )

    # --- DSR single-trial correction (validation/metrics.py) ---
    VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED: bool = Field(
        default=False,
        description=(
            "Opt-in fix for validation/metrics.py::deflated_sharpe_ratio's "
            "n_trials<=1 shortcut, which unconditionally returns 1.0 (a "
            "perfect deflated Sharpe) for any single-trial strategy instead "
            "of actually computing the DSR test statistic -- so a strategy "
            "with only one configuration always passes the 'DSR > 0.95' "
            "deployability gate regardless of how weak its observed Sharpe, "
            "skew, or kurtosis actually are. This bug is directly relied on "
            "today by 5 STRATEGY_REGISTRY strategies that hit DSR=1.000 "
            "exactly via this shortcut -- multifactor_lowvol_size, "
            "garch_vol_target, cross_sectional_momentum, "
            "relative_strength_xsec, timeseries_momentum (confirmed in "
            "docs/VALIDATION_STRATEGY_FIX_LOG.md) -- and are currently "
            "recorded deployable=True, so the corrected math ships opt-in "
            "rather than silently changing any currently-recorded verdict. "
            "False (the default) reproduces the pre-existing `return 1.0` "
            "shortcut byte-for-byte. True sets sr_0 = 0.0 (mathematically "
            "correct: with genuinely only one trial there is no "
            "multiple-testing selection-bias penalty to deflate for) and "
            "falls through to compute the REAL z_stat/norm.cdf from the "
            "actual sr_observed/skew/kurtosis/n_observations, instead of "
            "short-circuiting to a hardcoded perfect pass. Flipping this on "
            "requires a follow-up session with live-market data access to "
            "re-run scripts/refresh_validations.py against the 5 strategies "
            "named above and update docs/VALIDATION_STRATEGY_FIX_LOG.md "
            "before this can ever change what's actually live -- exactly "
            "like this codebase's other opt-in correctness levers (e.g. "
            "VALIDATION_HARNESS_OOS_GATE_ENABLED above)."
        ),
    )

    # --- Feature Drift PSI Detection ---
    FEATURE_DRIFT_PSI_ENABLED: bool = Field(
        default=True,
        description="Enable Population Stability Index check for feature drift.",
    )

    # --- LGBM ranker native MultiIndex CPCV (ml/lgbm_ranker.py) ---
    LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED: bool = Field(
        default=False,
        description=(
            "Opt-in: LGBMCrossSectionalRanker.train() calls "
            "CombinatorialPurgedCV.split() directly on the (date, ticker) "
            "MultiIndex panel (PR #648's native MultiIndex support) instead of "
            "flattening to a date-only index first before purging/embargoing. "
            "Default False preserves today's exact flatten-path behavior for "
            "every existing caller -- train()'s own use_native_multiindex_cv "
            "kwarg always overrides this when explicitly passed (True or "
            "False); this setting is only consulted when a caller leaves that "
            "kwarg unset (None). The native path additionally REQUIRES an "
            "explicit t1 (raises ValueError otherwise) -- CombinatorialPurgedCV "
            "cannot safely synthesize a default t1 across a MultiIndex -- while "
            "the flatten path keeps silently synthesizing a 'next row' default "
            "t1 when none is supplied, exactly as it always has."
        ),
    )
    ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY: bool = Field(
        default=True,
        description=(
            "Ships on (2026-12-01). AdvisoryOverlayStep fetches a live /quote only for symbols "
            "we might trade: held (Robinhood, Agentic, open main_pipeline paper positions), "
            "pipeline buy-side this cycle (Action Signal not HOLD and not a sell-side label such "
            "as RISK REDUCE), advisory buy-side last cycle, and symbols in execution_queue.json "
            "(2026-12-01: a sell signal on a name nobody holds cannot become an order, so it no "
            "longer buys a live quote). Every other symbol is priced from its "
            "newest stored bar close and labelled Recommendation.price_source='bar_close'. "
            "Scores are unchanged (price is the only differing input). An unreadable input "
            "fails open to live quotes for everyone. False = a live quote for every symbol."
        ),
    )
    ADVISORY_REUSE_PIPELINE_COMPUTE: bool = Field(
        default=True,
        description=(
            "Default on since 2026-11-22 (the live deployment already ran it on; the "
            "features-ship-on policy). OUTPUT-CHANGING vs off: main_orchestrator.py's advisory overlay "
            "(engine.advisory.evaluate(), run AFTER run_pipeline() has already "
            "GARCH-fit and forecast-fit every ticker once) reuses run_pipeline's "
            "already-computed dashboard_df['GARCH_Vol'] / dashboard_df['Forecast_30'] "
            "for that ticker instead of independently refitting GJR-GARCH and the "
            "full ARIMA/Holt-Winters/Prophet forecast ensemble a SECOND "
            "time -- eliminating the single largest redundant CPU cost per cycle. "
            "advisory.evaluate() only trusts a precomputed value when it is a real "
            "positive number; a missing/zero/failed upstream value falls through to "
            "the original independent fit (dead-letter safe -- CONSTRAINT #6), so "
            "this can only ever REMOVE a redundant fit, never silently drop one that "
            "already ran. StrategyEngine.evaluate_security() is deliberately NOT "
            "reused here (run_pipeline's own call omits context_extras, unlike "
            "advisory.evaluate()'s -- reusing it would silently zero out the "
            "cross-sectional-momentum/multifactor signal contributions), so scoring "
            "itself is always freshly computed with correct context. Because a fresh "
            "independent fit and a reused one are not guaranteed bit-identical "
            "(GARCH's numerical optimizer, Prophet's fit), turning "
            "this on can move Advisory_* column values slightly versus a fresh refit. "
            "When False, every advisory-overlay call passes "
            "precomputed_garch=None/precomputed_forecast=None, reproducing the exact "
            "pre-dedup behavior."
        ),
    )
    # Steps 5.2/5.3 of .claude/shrink_step5_retire_main_py_implementation_plan.md:
    # whether (and how) the orchestrator daemon's AgenticQueueStep writes the
    # Robinhood execution queue from its own advisory recommendations. All three
    # modes are implemented (pipeline/production_steps.py::AgenticQueueStep).
    #   off     = (default) the step does nothing, so nothing writes the queue
    #             (main.py, the writer before this setting, was archived in 5.5).
    #   shadow  = writes queue_sources/advisory.json + execution_queue.json under
    #             OUTPUT_DIR/shadow/ ONLY, never the real queue, and sends no
    #             push notification / risk-gate alert / block-log entry. For
    #             comparing queues (scripts/compare_shadow_queue.py).
    #   primary = the daemon is the real queue writer: it sends the run-summary
    #             push, runs the symbol watch engine, and writes the REAL
    #             queue_sources/advisory.json + execution_queue.json under
    #             OUTPUT_DIR with their side effects (new-intent push, risk-gate
    #             alerts, block log). The only queue writer since step 5.5.
    # Unknown values collapse to "off" via the validator below.
    DAEMON_AGENTIC_QUEUE_MODE: str = Field(
        default="off",
        description=(
            "Daemon agentic-queue writer mode: off | shadow | primary (default off). "
            "off = nothing writes the execution queue (main.py, the old writer, was "
            "archived in step 5.5; live runs primary). shadow = the daemon writes "
            "queue_sources/advisory.json and execution_queue.json under "
            "OUTPUT_DIR/shadow/ only, with no push notification, risk-gate alert or "
            "block-log write (scripts/compare_shadow_queue.py compared it with the "
            "retired main.py queue). primary = the daemon is the real queue "
            "writer: each cycle it sends the run-summary push, runs the symbol watch "
            "engine, and writes the real queue_sources/advisory.json and "
            "execution_queue.json under OUTPUT_DIR with their side effects (new-intent "
            "push, risk-gate alerts, block log). In "
            "every mode a cycle on synthetic (MockDataEngine) data, or one whose "
            "advisory overlay did not finish, writes nothing. Unknown values collapse "
            "to off."
        ),
    )
    # Number of worker threads for DataEngine.fetch_technical_raw() and
    # fetch_fundamentals_raw() (data_engine.py). Both were originally a serial
    # `for symbol in tickers:` loop making one blocking yfinance HTTP call at a
    # time -- pure I/O wait, so a thread pool collapses wall-clock time to
    # roughly N/workers. Each ticker's fetch is still isolated in try/except
    # (dead-letter resilience) regardless of concurrency. The bounded worker
    # count also serves as the de-facto rate limit, replacing the old serial
    # sleep(0.1)-every-5-tickers throttle in fetch_fundamentals_raw (which only
    # made sense when fetches didn't overlap).
    # Set to 1 to force the original sequential path.
    DATA_FETCH_MAX_CONCURRENCY: int = Field(
        default=8,
        description=(
            "Worker-thread count for DataEngine.fetch_technical_raw()/"
            "fetch_fundamentals_raw() in data_engine.py. 1 = sequential "
            "(original behavior). Results are always reassembled deterministically "
            "by symbol regardless of value."
        ),
    )
    # Per-sub-fetch bound for main_orchestrator.py::fetch_all_data_async()'s three
    # concurrent asyncio.to_thread() tasks (macro/fundamentals/technical). Added
    # 2026-08 after a real incident: none of the three had ANY timeout, and a
    # stalled FRED connection (via DataEngine.fetch_macro_raw()) blocked the
    # entire "data" pipeline stage -- and therefore the whole cycle -- forever,
    # with nothing else re-triggering a fresh cycle. See
    # docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md. A timeout
    # here is caught by the SAME existing per-task dead-letter isinstance(x,
    # Exception) handling already used for a raised exception (TimeoutError is
    # an Exception subclass) -- no new fallback logic needed.
    DATA_FETCH_TASK_TIMEOUT_SECONDS: float = Field(
        default=180.0,
        description=(
            "Per-sub-fetch timeout (seconds) for each of the three concurrent "
            "tasks in fetch_all_data_async() (macro/fundamentals/technical). "
            "On expiry that ONE sub-fetch degrades to its existing empty-dict "
            "dead-letter sentinel (matching a raised exception's handling "
            "exactly) rather than blocking the cycle forever. Grounded in "
            "FMP_MAX_SECONDS_PER_CYCLE (120.0, the fundamentals/technical "
            "path's own internal FMP wall-clock budget) plus headroom for the "
            "yfinance fallback path, while staying well below any hang that "
            "should be treated as abnormal."
        ),
    )
    # 2026-11-16: the 13:29 ET daemon cycle's fundamentals and technical
    # fetches both hit DATA_FETCH_TASK_TIMEOUT_SECONDS; the timed-out batches'
    # finished symbols were discarded, the empty price map tripped the
    # MockDataEngine fallback, and the whole 37-symbol cycle went synthetic.
    # Opt-in (default-value policy: changes what a cycle trades on).
    DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT: bool = Field(
        default=False,
        description=(
            "When a fundamentals or technical batch fetch in fetch_all_data_async() "
            "hits DATA_FETCH_TASK_TIMEOUT_SECONDS, keep the symbols that finished "
            "before the deadline instead of discarding the whole batch. Each batch "
            "(technical bars and fundamentals) is kept only when it covers at least "
            "DATA_FETCH_PARTIAL_MIN_COVERAGE of the requested symbols (otherwise today's "
            "empty result, and so the synthetic-data fallback, stands). Default False = "
            "today's behavior."
        ),
    )
    DATA_FETCH_PARTIAL_MIN_COVERAGE: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum fraction of requested symbols (benchmarks included) a timed-out "
            "technical-bars or fundamentals batch must have finished for "
            "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT to keep it. Below this the batch is "
            "discarded as before."
        ),
    )
    # Structural backstop for pipeline/runner.py::AsyncPipelineRunner.run()'s
    # generic `await asyncio.to_thread(step.run, ctx)` dispatch -- added
    # 2026-08 as a follow-up to the FRED-timeout incident: this exact call
    # site was named in that incident as one of two independently-unbounded
    # paths, but the landed fix bounded FRED itself (data_engine.py), not
    # this generic dispatcher. A future step that makes an unbounded call
    # (the same mistake that caused the original incident) would otherwise
    # reproduce the identical symptom with nothing to catch it.
    PIPELINE_STEP_TIMEOUT_SECONDS: float = Field(
        default=1800.0,
        description=(
            "Per-step timeout (seconds) for AsyncPipelineRunner.run()'s "
            "synchronous-step dispatch (pipeline/runner.py). On expiry the "
            "step raises TimeoutError, which propagates exactly like any "
            "other step exception already does (this runner deliberately "
            "does not wrap steps in a blanket try/except -- see its own "
            "module docstring). Generous enough for the heaviest step "
            "(forecasting across many tickers through a "
            "ThreadPoolExecutor), and well below "
            "PIPELINE_STALL_ALERT_SECONDS (3600s) so this fires and lets the "
            "daemon reschedule the next cycle before the stall alert would "
            "even need to trigger. See "
            "docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md. "
            "Raised from the original 900.0 on 2026-08-27 (same day as "
            "introduction): the very first two live daemon cycles after "
            "deploy both legitimately exceeded 900s (~1380s each, per "
            "pipeline_runs.duration_seconds) and were killed by this guard "
            "-- not a hang, but the 'Computational Core (Processing)' step "
            "genuinely running long while contending with concurrent "
            "operator-launched jobs (a multi-strategy refresh_validations.py "
            "CPCV backtest and a GDELT/EDGAR/FMP-throttled "
            "backfill_sentiment_history.py run) sharing this machine's CPU "
            "and the same rate-limited external APIs. Historical successful "
            "full cycles typically ran 250-340s total under normal (no "
            "contention) conditions, so 1800s leaves headroom for this kind "
            "of contention without approaching PIPELINE_STALL_ALERT_SECONDS. "
            "This does not relax the original hang protection -- a step "
            "that is genuinely wedged (not merely contended) still gets "
            "killed and the daemon still recovers; it only accepts a wider "
            "window of legitimate slowness before doing so."
        ),
    )
    # How long the daemon waits, after a cycle ends, for that cycle's worker
    # threads before it frees the run slot anyway. Replaces asyncio.run()'s
    # hard-coded 300 s join (THREAD_JOIN_TIMEOUT). Safe to keep short because
    # a finished or timed-out cycle is marked abandoned (pipeline/cycle_abandon.py),
    # so a leftover thread writes nothing more.
    DAEMON_CYCLE_THREAD_JOIN_SECONDS: float = Field(
        default=30.0,
        ge=0.0,
        description=(
            "Seconds the orchestrator daemon waits, after a cycle returns or "
            "fails, for that cycle's worker threads (asyncio.to_thread steps "
            "and data fetches) before freeing the run slot. A thread still "
            "running after this is left behind as abandoned: it writes nothing "
            "durable (pipeline/cycle_abandon.py) and is counted in the daemon's "
            "status()['abandoned_threads_alive']. Replaces asyncio.run()'s "
            "fixed 300 s join, which kept POST /run answering 409 for up to "
            "5 minutes after a step timeout."
        ),
    )
    # Wall-clock ceiling (seconds) for ProcessingEngine.calculate_fundamental_metrics()'s
    # per-ticker HistoricalStore.get_fundamentals() refresh loop -- added 2026-08 after a
    # real incident: unlike DATA_FETCH_TASK_TIMEOUT_SECONDS above (which bounds
    # DataEngine.fetch_all_data_async()'s three CONCURRENT sub-fetches), this loop is
    # SEQUENTIAL and per-ticker, so a single unreachable/slow fundamentals provider (FMP or
    # yfinance, depending on FUNDAMENTALS_SOURCE) stacks its own per-call timeout+retry cost
    # across every remaining ticker with nothing capping the total -- confirmed live to hang
    # the whole pipeline cycle for ~1199s. See
    # docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md.
    PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE: float = Field(
        default=60.0,
        description=(
            "Hard wall-clock ceiling (seconds) for ProcessingEngine."
            "calculate_fundamental_metrics()'s per-ticker HistoricalStore.get_fundamentals() "
            "refresh loop. A single unreachable/slow fundamentals provider (FMP or "
            "yfinance, depending on FUNDAMENTALS_SOURCE) can otherwise stack its own "
            "per-call timeout+retry cost across every remaining ticker with no overall "
            "ceiling -- confirmed live to hang the whole pipeline cycle for ~1199s. Once "
            "this budget elapses, the live refresh is skipped for the rest of the cycle "
            "(each remaining ticker falls back to its existing DTO-only fundamentals, "
            "dead-letter resilience per CONSTRAINT #6) rather than blocking indefinitely. "
            "See docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md."
        ),
    )
    # Worker threads for the SEC EDGAR backfill's per-ticker companyfacts fetch
    # (scripts/backfill_edgar_fundamentals.py). Defaults to 4, LOWER than the
    # DATA_FETCH sibling above, because this is a MEMORY knob, NOT a rate-limit
    # knob: unlike the DATA_FETCH loop, the worker count here does NOT serve as
    # the de-facto rate limit -- edgar_fundamentals._throttle() (a thread-safe
    # 150ms gap) already guarantees SEC's ≤10 req/s limit for ANY worker count.
    # A large filer's parsed companyfacts JSON is 50-150 MB resident, so 8
    # concurrent could hold ~1.2 GB vs ~600 MB at 4. And because json.loads /
    # get_all_filed_dates hold the GIL, only the download wait parallelizes --
    # the speedup is real but sublinear past ~4. Set to 1 for the original
    # sequential path.
    EDGAR_MAX_CONCURRENCY: int = Field(
        default=4,
        description=(
            "Worker-thread count for the SEC EDGAR backfill per-ticker fetch in "
            "scripts/backfill_edgar_fundamentals.py. 1 = sequential. A memory "
            "knob, not a rate-limit knob (the throttle enforces SEC's limit at "
            "any value). Results are reassembled deterministically by ticker."
        ),
    )
    # Refresh cadence (seconds) for the persistent orchestrator daemon's
    # internal timer thread (desktop/daemon_runtime.py). 0 (the default)
    # disables the timer entirely -- the daemon then only runs cycles when
    # explicitly triggered (on-demand via the future command API). The
    # standalone entrypoint's --interval CLI flag overrides this when passed.
    ORCHESTRATOR_INTERVAL_SECONDS: int = Field(
        default=0,
        description=(
            "Seconds between automatic orchestrator daemon cycles. 0 = "
            "on-demand only (no internal timer). Overridable via the "
            "daemon entrypoint's --interval flag."
        ),
    )
    # Read-only stall watchdog, added 2026-08 after a real incident: a pipeline
    # cycle wedged in the "data" stage (unbounded FRED call, see
    # DATA_FETCH_TASK_TIMEOUT_SECONDS / FRED_REQUEST_TIMEOUT_SECONDS above and
    # docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md) for 2.5
    # days with nothing surfacing that fact -- the daemon's Control/Pilots APIs
    # stayed responsive throughout (they run on a separate thread from the
    # cycle), so nothing looked obviously broken until an operator happened to
    # ask. Deliberately alert-only, never auto-restart/auto-cancel: forcibly
    # killing a mid-flight cycle risks corrupting partial state, and this same
    # process hosts the APIs the webapp depends on -- trading a silent hang for
    # a guaranteed outage on every future stall would be a regression, not a
    # fix. Defaults to True (a deliberate deviation from this repo's usual
    # "new instrumentation defaults off" convention): this is pure read-only
    # alerting with zero external blast radius when no webhook/email channel is
    # configured (observability.alerts._active_channels() always includes
    # "console"), it targets a proven, costly incident, and it never mutates
    # anything.
    PIPELINE_STALL_ALERT_ENABLED: bool = Field(
        default=True,
        description=(
            "Enable OrchestratorDaemon.maybe_alert_on_pipeline_stall(), which "
            "fires a WARNING (via observability.alerts.send_alert, "
            "dedup_key='pipeline_stall') whenever output/progress.json reports "
            "state='running' with no update for longer than "
            "PIPELINE_STALL_ALERT_SECONDS. Read-only -- never restarts the "
            "daemon or cancels the wedged cycle."
        ),
    )
    DAEMON_MEMORY_GUARD_ENABLED: bool = Field(
        default=True,
        description=(
            "Enable OrchestratorDaemon.maybe_warn_on_memory() (shared/memory_guard.py): "
            "logs the daemon's resident memory (RSS) and the host's free memory after every "
            "cycle and on each timer wake, and fires a WARNING alert (dedup_key="
            "'daemon_memory') when the daemon's RSS exceeds DAEMON_MEMORY_WARN_RSS_GB or the "
            "host's available memory falls below DAEMON_MEMORY_WARN_AVAILABLE_GB (or macOS "
            "reports critical memory pressure). Read-only: never restarts the daemon or "
            "cancels a cycle. Added 2026-11-25 after the Mac mini ran out of RAM "
            "(docs/known_issues/mac_mini_ram_exhaustion_2026_11.md)."
        ),
    )
    DAEMON_MEMORY_WARN_RSS_GB: float = Field(
        default=4.0,
        gt=0,
        description=(
            "Daemon resident memory (GiB) above which maybe_warn_on_memory() alerts. A freshly "
            "started daemon measured ~0.6 GiB on the 16 GB Mac (2026-11-25); steady growth "
            "past this points at a leak or an unbounded cache, not normal warm engines."
        ),
    )
    DAEMON_MEMORY_WARN_AVAILABLE_GB: float = Field(
        default=1.0,
        ge=0,
        description=(
            "Host available memory (GiB) below which maybe_warn_on_memory() alerts, whatever "
            "uses it. 0 turns the host check off (the RSS check stays)."
        ),
    )
    PIPELINE_STALL_ALERT_SECONDS: int = Field(
        default=3600,
        description=(
            "Threshold (seconds) of no progress.json update while "
            "state='running' before the stall alert fires. Set well above "
            "DATA_FETCH_TASK_TIMEOUT_SECONDS's worst case and any legitimate "
            "single pipeline-stage duration -- still two orders of magnitude "
            "below the multi-hour/multi-day hang this was added to catch. "
            "Raised from the original 1800 to 3600 on 2026-08-27, in lockstep "
            "with PIPELINE_STEP_TIMEOUT_SECONDS's 900->1800 bump (see that "
            "field's own description for the incident that prompted it) -- "
            "kept at exactly 2x PIPELINE_STEP_TIMEOUT_SECONDS to preserve "
            "the original design margin: the per-step timeout should always "
            "fire, and let the daemon reschedule, well before this stall "
            "alert would ever need to."
        ),
    )
    # Gate automatic interval-triggered pipeline cycles to extended market hours.
    ORCHESTRATOR_EXTENDED_HOURS_ONLY: bool = Field(
        default=True,
        description=(
            "Skip automatic interval-triggered pipeline cycles (the daemon's "
            "timer) outside the 4am-8pm ET weekday window "
            "(shared.market_hours.is_extended_hours) -- not strict 9:30-16:00 RTH. "
            "Manual/on-demand triggers (webapp buttons, API calls) are never gated. "
            "No holiday calendar is applied (same known limitation as "
            "is_us_market_open); default True fixes previously-unconditional 24/7 "
            "automatic runs."
        ),
    )
    # Cross-process settings hot-reload: whether the persistent orchestrator
    # daemon (desktop/orchestrator_daemon.py) periodically re-checks
    # output/runtime_flags.json for changes written by ANOTHER process (e.g.
    # a Pilots-PWA settings PUT served by a separate `api/pilots_api.py`
    # process) and applies them onto its own long-lived `settings` singleton.
    # A store write served by the daemon's OWN process (PILOTS_API_ENABLED=True,
    # hosting pilots_api inside the daemon) already applies immediately via
    # the settings-store write path's own in-process apply -- this
    # flag only matters for a store write from a DIFFERENT process. True
    # (the default) enables cross-process hot-reloading: the daemon
    # periodically re-reads the store and applies changes without a
    # restart. False reproduces the original behavior, where a
    # cross-process write only took effect on the daemon's next restart.
    RUNTIME_FLAGS_REFRESH_ENABLED: bool = Field(
        default=True,
        description=(
            "Periodically re-check output/runtime_flags.json for changes "
            "written by another process and apply them onto this daemon's "
            "live settings. True (default) enables cross-process hot-reloading "
            "of live-safe settings without requiring a full restart."
        ),
    )
    # Poll cadence for the refresher above. Irrelevant when the flag is off.
    # Deliberately independent of ORCHESTRATOR_INTERVAL_SECONDS (the pipeline
    # cycle cadence) -- a settings check is a single os.stat() plus, only on
    # a real change, one validated re-apply, cheap enough to poll far more
    # often than a full pipeline cycle without meaningful cost.
    RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS: int = Field(
        default=30,
        gt=0,
        description=(
            "Seconds between the orchestrator daemon's checks of "
            "output/runtime_flags.json for cross-process changes. Only "
            "consulted when RUNTIME_FLAGS_REFRESH_ENABLED is True."
        ),
    )
    # Total wall-clock budget (2026-07 fix) for desktop/orchestrator_daemon.py's
    # _teardown() -- ONE explicit, published number every parent supervisor
    # sizes its own kill timeout against, replacing what used to be an
    # unreconciled sum of independent hardcoded values (5s Control-API join +
    # 5s Pilots-API join + a 10s daemon.shutdown() call that ITSELF hardcoded
    # a 5s timer-thread join before its own poll -- 20-25s nobody had actually
    # added up). Enforced as a single monotonic deadline captured at the top
    # of _teardown(): each stage gets min(its own fixed ceiling, time left on
    # the deadline), so raising or lowering this number can only ever be a
    # STRICT tightening or loosening of the total, never a surprise from one
    # sub-stage alone.
    #
    # Does NOT wait out an in-flight pipeline cycle -- daemon.shutdown()
    # polls for one, then gives up and returns anyway; a cycle can take
    # minutes and there is no safe way to abort mid-flight (see
    # pipeline/runner.py's own docstring on why). This budget only bounds the
    # genuinely-bounded stages: uvicorn drain, timer-thread join, and that
    # final poll's own grace period.
    #
    # 25.0 is the outer bound of every configuration reachable BEFORE this
    # fix (20s with the Pilots API off, 25s with it on -- production, via
    # launchd, runs with it on) -- so this default cannot make any existing
    # deployment's teardown budget shorter than it already was. Raising it
    # without ALSO raising the outer supervisor timeouts that must exceed it
    # (launchd's ExitTimeOut, systemd's TimeoutStopSec) makes shutdown WORSE,
    # not better -- the
    # daemon would simply get SIGKILLed mid-teardown at a different point.
    # See docs/RUNBOOK.md's shutdown-budget-ladder table.
    DAEMON_SHUTDOWN_TIMEOUT_SECONDS: float = Field(
        default=25.0,
        description=(
            "Total seconds budgeted for the orchestrator daemon's graceful "
            "teardown (Control API + Pilots API drain, timer-thread join, "
            "final in-flight-run poll). Does not wait out an in-flight "
            "pipeline cycle. Must stay below the outer supervisor timeouts "
            "(launch_app.command, launchd ExitTimeOut, systemd "
            "TimeoutStopSec) or shutdown gets worse, not better."
        ),
    )
    SIGNAL_WEIGHTS: dict[str, float] = Field(
        default_factory=lambda: {
            "macro_regime": 45.0,
            "graham_value": 15.0,
            "dividend_quality": 25.0,
            "macd_momentum": 15.0,
            "aroon_trend": 15.0,
            "forecast_alignment": 10.0,
            "relative_strength": 10.0,
            "rsi_extremes": 20.0,
            "sortino_drawdown": 10.0,
            "edge_garch": 35.0,
            "timeseries_momentum": 15.0,
            "cross_sectional_momentum": 15.0,
            "rsi2_mean_reversion": 10.0,
            "multifactor": 15.0,
            # MUST stay 0.0: regime_multiplier carries the HMM second opinion
            # as a position-sizing multiplier (StrategyEngine reads its
            # confidence field directly), not a score contribution -- its
            # compute() always returns score=0.0 regardless of this weight,
            # but the explicit 0.0 here documents and lets Gravity audit the
            # "no directional alpha" invariant structurally.
            "regime_multiplier": 0.0,
            # LightGBM cross-sectional ranker (one ensemble member — modest weight
            # until the model accumulates enough history to earn a larger share).
            "lgbm_ranker": 0.10,
            # News / earnings catalyst (Tier 2.4) — modest weight until the
            # module accumulates a track record (FinBERT or lexicon fallback).
            "news_catalyst": 10.0,
            # Sector-Neutral Earnings-Quality Rank (accrual quality +
            # gross profitability, ranked within sector) — 15.0 matches the
            # magnitude convention used by the other multi-input
            # cross-sectional modules (cross_sectional_momentum, multifactor).
            # NOTE: its raw inputs (accrual_ratio, gross_profitability)
            # reach the live per-cycle universe only when
            # SNEQR_LIVE_QUALITY_FACTS_ENABLED is True (default True since
            # 2026-11-21). With the flag off this module contributes 0.0 (neutral, via its own
            # WARNING-logged missing-column guard) -- see
            # docs/signals/sector_quality_rank.md's Live Inputs section.
            "sector_quality_rank": 15.0,
            # vrp_premium_selling / options_flow_sentiment were retired from
            # live scoring with the options desk (2026-09, step 3d'); a stale
            # weight for either in .env is ignored (no registered module).
        },
        description="Weights for individual quantitative signal modules."
    )

    # --- Regime-Conditional Signal Weights (Tier 2.1) ---
    # Optional per-regime weight overrides.  When non-empty, SignalAggregator
    # merges these on top of the flat SIGNAL_WEIGHTS for the current macro
    # regime, so e.g. mean-reversion can be boosted in RISK ON and suppressed
    # in RECESSION without touching the default dict.
    #
    # Format (JSON in .env):
    #   REGIME_SIGNAL_WEIGHTS={
    #     "RISK ON":      {"rsi2_mean_reversion": 20.0, "timeseries_momentum": 25.0},
    #     "RECESSION":    {"rsi2_mean_reversion": 0.0, "macro_regime": 60.0},
    #     "CREDIT EVENT": {"rsi2_mean_reversion": 0.0, "macro_regime": 60.0},
    #     "_default":     {}
    #   }
    #
    # Only keys listed in a regime dict are overridden; all other modules
    # keep their SIGNAL_WEIGHTS values.  An empty dict (the project default)
    # preserves the flat-dict behavior exactly — fully backward-compatible.
    # "_default" is used as a catch-all when the current regime has no entry.
    REGIME_SIGNAL_WEIGHTS: dict[str, dict[str, float]] = Field(
        default_factory=dict,
        description=(
            "Per-regime signal weight overrides merged onto SIGNAL_WEIGHTS. "
            "Keys are macro regime names ('RISK ON', 'RECESSION', etc.) or "
            "'_default' for catch-all. Empty dict (default) = flat weights for "
            "all regimes (backward-compatible)."
        ),
    )

    # --- Dynamic signal weights (signals/dynamic_weights.py) ---
    # Plan: .claude/dynamic_signal_weights_implementation_plan.md. Each cycle
    # the daemon computes a per-module weight multiplier from the module's
    # latest deployability verdict (a decaying prior) and its live
    # cross-sectional IC (signal_module_scores_daily panel), smooths it, and
    # records the decision in the state snapshot ("dynamic_signal_weights").
    #   off    = nothing is computed or recorded; weights exactly as before.
    #   shadow = computed, recorded and explained every cycle, NOT applied:
    #            Score / Action Signal / Score_Components are byte-identical
    #            to off (default).
    #   on     = the smoothed multipliers are applied to the regime-resolved
    #            weights (no rescaling: downweighting shrinks scores toward 50).
    # Unknown values collapse to "off" via the validator below.
    DYNAMIC_SIGNAL_WEIGHTS_MODE: str = Field(
        default="shadow",
        description=(
            "Dynamic signal-weight mode: off | shadow | on (default shadow). shadow "
            "computes, records and explains per-module weight multipliers every cycle "
            "(gate verdict prior + live cross-sectional IC) without applying them, so "
            "scores are unchanged. on applies them to the regime-resolved "
            "SIGNAL_WEIGHTS (bounded [MIN_MULTIPLIER, 1.25], no rescaling). off "
            "computes nothing. Unknown values collapse to off."
        ),
    )
    DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        description=(
            "Lowest weight multiplier the dynamic signal-weight scheme may assign a "
            "module (0.25 = a module keeps at least a quarter of its weight). With the "
            "current gate/IC factors (each >= 0.5) the lowest multiplier actually "
            "reachable is 0.5, so the default floor is a defensive bound; a value "
            "above 0.5 does bind."
        ),
    )
    DYNAMIC_WEIGHTS_PAPER_PRIOR_N: int = Field(
        default=30,
        ge=1,
        le=1000,
        description=(
            "Prior strength of the realized-paper-evidence input to the dynamic "
            "signal-weight scheme: a module sleeve's excess expectancy over the random "
            "control (pilots/paper_outcomes.py) is shrunk toward 0 by "
            "n / (n + this) before it moves the multiplier (default 30 = a sleeve needs "
            "30 closed trades to count half). A module without a measurable sleeve "
            "excess simply drops this input and the blend renormalizes over gate + IC. "
            "Inert while DYNAMIC_SIGNAL_WEIGHTS_MODE is shadow/off (recorded, not applied)."
        ),
    )
    DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS: int = Field(
        default=10,
        ge=1,
        le=60,
        description=(
            "Forward-return horizon (trading days) of the live per-module IC used by "
            "the dynamic signal-weight scheme. A day counts only once its horizon "
            "has matured."
        ),
    )
    DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS: int = Field(
        default=120,
        ge=5,
        le=750,
        description=(
            "Number of matured trading days with a defined IC in the live per-module IC "
            "window of the dynamic signal-weight scheme. The IC counts as mature only "
            "when n_eff = days / IC_HORIZON_DAYS >= 6, so window / horizon must be >= 6 "
            "(preflight WARNs otherwise); 120 / 10 allows n_eff up to 12."
        ),
    )

    # --- Database Backend (db_config.py — dual-backend seam) ---
    # Full SQLAlchemy connection URL. When unset (None), the platform's
    # SQLAlchemy ORM stores (transactions_store, volatility/iv_engine) resolve
    # to the local quant_platform.db SQLite file — today's behavior, unchanged.
    # Set to a postgresql://user:pass@host/db URL to move the trades / iv_history
    # tables to Postgres. May embed credentials — this value is NEVER logged.
    DATABASE_URL: Optional[str] = Field(
        default=None,
        description=(
            "Full SQLAlchemy DB URL (postgresql://… or sqlite:///…). None → local "
            "quant_platform.db. May embed credentials; never logged."
        ),
    )
    DB_POOL_SIZE: int = Field(
        default=5,
        description=(
            "SQLAlchemy connection pool size (Postgres backend only; ignored for SQLite)."
        ),
    )
    DB_MAX_OVERFLOW: int = Field(
        default=10,
        description=(
            "SQLAlchemy pool max overflow connections (Postgres backend only; ignored for SQLite)."
        ),
    )
    # Optional dedicated read-only Postgres DSN for db_config.create_readonly_db_engine().
    # `postgresql_readonly=True` (used when this is unset) is a session GUC any
    # connected client can flip back — defense-in-depth, not a hard boundary. Set
    # this to a DSN authenticating as a RESTRICTED ROLE with no INSERT/UPDATE/
    # DELETE/DDL grants (see db_config.py's create_readonly_db_engine docstring
    # for the CREATE ROLE script) to get a genuine database-ENFORCED read-only
    # boundary, matching SQLite's mode=ro. Only consulted on the Postgres branch;
    # SQLite ignores this (mode=ro is already a hard boundary there). None →
    # today's postgresql_readonly-only behavior, unchanged. May embed
    # credentials; never logged (CONSTRAINT #3).
    MCP_DATABASE_URL_RO: Optional[str] = Field(
        default=None,
        description=(
            "Optional read-only Postgres DSN (a restricted ROLE with no write "
            "grants) for the MCP query surface. None → falls back to "
            "postgresql_readonly=True on the primary DATABASE_URL. Never logged."
        ),
    )

    # --- Historical Persistence (data/historical_store.py, Tier 2.3) ---
    # Gates all DB read/write routing through HistoricalStore.  Setting False
    # reproduces today's behavior exactly — every call goes directly to the
    # live provider without touching the DB.
    HISTORICAL_STORE_ENABLED: bool = Field(
        default=True,
        description=(
            "Master flag for HistoricalStore DB routing. When True, OHLCV bars "
            "and account snapshots are read from / written to quant_platform.db. "
            "First call for a symbol = full BARS_BACKFILL_DAYS backfill; "
            "subsequent calls = delta only. Set False to reproduce pre-Tier-2.3 "
            "behavior (all fetches go directly to the live provider)."
        ),
    )
    BARS_BACKFILL_DAYS: int = Field(
        default=504,
        description=(
            "CALENDAR days of daily bars the pipeline reads (504 ≈ 1.4 years ≈ 347 trading days), never fewer "
            "than 450 (data/bars_window.py: the 12-1m cross-sectional momentum needs 275 closes, and a "
            "400-day window held only 274 on Monday mornings); the first-ever fetch for a symbol asks the "
            "provider for this many BARS (≈ 2 years). Subsequent fetches are incremental."
        ),
    )
    BARS_INTRADAY_REFRESH_MINUTES: float = Field(
        default=180.0,
        ge=0.0,
        description=(
            "Minutes an in-progress daily bar (today's partial bar, stored "
            "before the 16:30 ET final cutoff) is served from the DB before "
            "HistoricalStore refetches it (default 180, since 2026-12-01). "
            "Before this every hourly cycle refetched today's partial bar for "
            "every symbol (~239 FMP calls a cycle, almost all of them this). "
            "The first bar of the day, the one refresh after the 16:30 ET "
            "cutoff, incremental top-ups and drift checks are unchanged. "
            "0 = refresh on every call (the old behaviour)."
        ),
    )
    FUNDAMENTALS_REFRESH_DAYS: int = Field(
        default=1,
        description=(
            "Maximum age (calendar days) of a cached fundamentals row before "
            "HistoricalStore.get_fundamentals() refetches from the provider. "
            "1 = daily refresh. Fundamentals rarely change intraday, so 1 day "
            "is the recommended minimum. Set 0 to always refetch."
        ),
    )
    MACRO_REFRESH_HOURS: int = Field(
        default=12,
        description=(
            "Minimum age (hours) of the most-recent macro_history row before "
            "HistoricalStore.get_macro() triggers a FRED top-up. FRED publishes "
            "VIXCLS daily and T10Y2Y daily; 12 h ensures we top up at most twice "
            "per day while not running stale for longer than half a trading session."
        ),
    )
    PIT_CAPTURE_ENABLED: bool = Field(
        default=True,
        description=(
            "When True, the orchestrator writes TODAY's cross-sectional PIT "
            "feature snapshot to LOCAL_DATA_ROOT/ml_feature_cache/ (via "
            "ml.data.store.PITFeatureStore) right after signal pre_compute: an "
            "archive of what the live cycle actually saw. NOTE (2026-11-22): no "
            "trainer reads it yet -- ml/training_data.py rebuilds its own panel "
            "(PITFeatureStore.for_training(), a separate folder), so the archive "
            "does not yet feed retrains. "
            "Dead-lettered: any capture failure is logged and never crashes the "
            "pipeline. Set False to disable forward-going capture entirely."
        ),
    )
    NEWS_HISTORY_CAPTURE_ENABLED: bool = Field(
        default=True,
        description=(
            "When True, NewsCatalystSignal.pre_compute() writes each cycle's "
            "live news-sentiment scores to HistoricalStore's news_history table "
            "(via HistoricalStore.save_news_sentiment()), forward-archiving "
            "real point-in-time history so a genuine backtest becomes possible "
            "after enough history accumulates. No backtest reads this table "
            "yet. Dead-lettered: any capture failure is logged and never "
            "crashes the pipeline. Set False to disable forward-going capture "
            "entirely."
        ),
    )
    SENTIMENT_INGESTION_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for NewsCatalystSignal.pre_compute()'s multi-source "
            "ingestion step (data/sentiment_sources.py's CompositeSentimentSource "
            "-- Yahoo RSS/GDELT/EDGAR). False (the default) is a complete "
            "no-op: no network call is attempted for any symbol, matching this "
            "codebase's convention for opt-in networked features "
            "(GRAVITY_AI_RUNNER_ENABLED defaults False the same way). This exists "
            "because two of the three sources (Yahoo RSS, GDELT) need no API key "
            "and so have no other way to stay quiet by default -- unlike "
            "EDGAR, which already degrades to a no-op when its "
            "credentials are absent. Set True in .env to actually start "
            "accumulating sentiment_ingestion_audit history; until then, "
            "SENTIMENT_PIT_MIN_MONTHS never starts counting."
        ),
    )
    SENTIMENT_AUDIT_ENABLED: bool = Field(
        default=True,
        description=(
            "When True, sentiment-ingestion sources write each ingested "
            "document to HistoricalStore's sentiment_ingestion_audit table "
            "(via HistoricalStore.save_sentiment_documents()) -- the per-"
            "document point-in-time archive underlying the credibility-"
            "weighted sentiment signal (Sentiment Pipeline Phase 2+). Same "
            "on/off shape as NEWS_HISTORY_CAPTURE_ENABLED. Dead-lettered: any "
            "capture failure is logged and never crashes the pipeline. Has no "
            "effect while SENTIMENT_INGESTION_ENABLED is False (nothing is ever "
            "fetched to archive in the first place)."
        ),
    )
    SENTIMENT_PIT_MIN_MONTHS: int = Field(
        default=6,
        description=(
            "Minimum months of accumulated point-in-time history in "
            "news_history / sentiment_ingestion_audit required before the "
            "validation harness may make a deployability claim for a "
            "sentiment-derived signal -- matches the '~6-12 months' policy "
            "already documented in docs/signals/news_catalyst.md. Read by "
            "the validation gating check, never re-typed as a literal "
            "elsewhere. A future gating check should apply this PER SOURCE "
            "GROUP via HistoricalStore.get_sentiment_archive_depth_by_source() "
            "-- institutional sources (gdelt/edgar, backfillable via "
            "scripts/backfill_sentiment_history.py with zero credibility bias) "
            "can honestly satisfy this bar much sooner than live-only "
            "accumulation; one blended check across all sources would "
            "overstate confidence in whichever source is actually shallowest."
        ),
    )

    # --- Multi-source sentiment ingestion (Sentiment Pipeline Phase 3,
    # data/sentiment_sources.py) ---
    # Free-first sources by default (Yahoo RSS, GDELT, SEC/EDGAR; Reddit and
    # Finnhub were removed 2026-09). Each source is independently try/excepted in
    # CompositeSentimentSource -- one source's outage or missing credentials
    # never blocks the others (CONSTRAINT #6). A paid feed can be added later
    # as a SentimentSource subclass without changing this list's shape.
    SENTIMENT_SOURCES: str = Field(
        default="yahoo_rss,gdelt,edgar",
        description=(
            "Comma-separated list of enabled data/sentiment_sources.py "
            "provider names. Mirrors the MARKET_DATA_PROVIDER selection "
            "pattern in data/market_data.py, but as a fan-out set rather "
            "than a mutually-exclusive choice -- every listed source "
            "contributes documents each cycle. Removing a name disables "
            "that source without touching code. An unknown name (e.g. the "
            "removed 'reddit'/'finnhub') is logged and skipped. "
            "'fmp_news' (data/sentiment_sources.py's FMPNewsSource) is "
            "EXCLUDED from the default, even though "
            "FMP is this codebase's primary market-data/fundamentals/news "
            "provider (MARKET_DATA_PROVIDER='fmp', FUNDAMENTALS_SOURCE='fmp', "
            "FMP_NEWS_ENABLED default True): NewsCatalystSignal.pre_compute()'s "
            "_score_via_provider() -> signals.news_catalyst."
            "fetch_company_headlines() already calls the SAME data.fmp_client."
            "stock_news() endpoint FMP-first, per symbol, every cycle, whenever "
            "FMP_NEWS_ENABLED+FMP_API_KEY are set. Since FMP PR 3 both read "
            "one persisted per-symbol news store (data/fmp_news_store.py), so "
            "adding 'fmp_news' no longer fires a second /news/stock call per "
            "symbol per cycle (the two share one newest-gap fetch); it adds "
            "the same headlines to the multi-source audit, not broader data."
        ),
    )
    SENTIMENT_COMMENT_SOURCES: str = Field(
        default="reddit,stocktwits",
        description=(
            "Comma-separated subset of SENTIMENT_SOURCES provider names "
            "classified as investor-forum COMMENT sources (subjective, "
            "retail-authored) rather than NEWS sources (objective, "
            "editorially-published) -- see data/sentiment_source_class.py's "
            "classify_source(). Every source_name NOT listed here is treated "
            "as news. 'reddit' stays listed only so historical audit rows from "
            "the removed RedditSource still classify as comments. 'stocktwits' is a real source (data.sentiment_sources."
            "StockTwitsSource) but is not itself in SENTIMENT_SOURCES' "
            "default fan-out and requires STOCKTWITS_ENABLED to actually "
            "fetch anything -- listing it here only pre-classifies it, it "
            "does not enable it."
        ),
    )
    SENTIMENT_INDEX_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the composite sentiment index S_t = "
            "w1*news_score + w2*review_score (signals/sentiment_index.py). "
            "False (the default) is a complete no-op: no "
            "sentiment_ingestion_audit read is attempted. Reuses "
            "SECTOR_SELECTION_W1/SECTOR_SELECTION_W2 for w1/w2 rather than "
            "a second, redundant weight pair -- see that pair's own "
            "description and signals/sentiment_index.py's module docstring."
        ),
    )
    SENTIMENT_INGESTION_LOOKBACK_DAYS: int = Field(
        default=1,
        description=(
            "Calendar days of lookback each CompositeSentimentSource.fetch_all() "
            "cycle requests from every enabled source (Yahoo RSS/GDELT/"
            "EDGAR). Deliberately shorter than NEWS_LOOKBACK_DAYS "
            "(the FMP headline signal's own 7-day window): these are "
            "higher-velocity sources meant to be polled frequently. Every "
            "cycle re-fetches the whole window; documents an earlier cycle "
            "already archived are skipped by sentiment_ingestion_audit's "
            "UNIQUE doc_key (docs/known_issues/"
            "sentiment_audit_duplicate_rows_2026_11.md), but the fetch cost "
            "still grows with this window."
        ),
    )
    # ── GDELT shared rate limiter ────────────────────────────────────────
    # GDELT publishes no hard rate-limit number, so these are a conservative
    # choice tunable against observed behaviour, NOT a documented contract.
    # One budget is shared by both GDELT consumers (GDELTSource's per-symbol
    # artlist calls and GDELTVolumeSource's per-sector timelinevol calls) --
    # see data/sentiment_sources.py's "GDELT shared rate limiter" section.
    # GDELT_MIN_REQUEST_INTERVAL_SECONDS=0 with GDELT_MAX_RETRIES=0 and
    # GDELT_COOLDOWN_THRESHOLD=0 reproduces the pre-limiter behaviour exactly.
    GDELT_MIN_REQUEST_INTERVAL_SECONDS: float = Field(
        default=5.0,
        description=(
            "Minimum seconds between GDELT DOC API request ISSUANCE, shared "
            "process-wide across GDELTSource and GDELTVolumeSource. Sized for "
            "the case that actually breaks without it: a multi-month "
            "backfill (scripts/backfill_sentiment_history.py) fires ~26 "
            "windowed requests PER SYMBOL, which unthrottled draws HTTP 429 "
            "for substantially all of them. Note the interaction with "
            "SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE: these sleeps count "
            "against that budget, so a live cycle covers fewer symbols' GDELT "
            "documents per pass than an (unthrottled, largely 429-ing) one "
            "attempted to. 0 disables spacing entirely."
        ),
    )
    GDELT_MAX_RETRIES: int = Field(
        default=2,
        description=(
            "Retries after a GDELT HTTP 429/5xx before the request is given "
            "up on, with exponential backoff from "
            "GDELT_RETRY_BACKOFF_SECONDS (a Retry-After response header, when "
            "present and parseable, takes precedence over the computed wait). "
            "0 disables retrying."
        ),
    )
    GDELT_RETRY_BACKOFF_SECONDS: float = Field(
        default=5.0,
        description=(
            "Base seconds for the GDELT retry backoff; attempt N waits "
            "GDELT_RETRY_BACKOFF_SECONDS * 2**N unless the server sent a "
            "Retry-After header."
        ),
    )
    GDELT_COOLDOWN_THRESHOLD: int = Field(
        default=3,
        description=(
            "Consecutive FAILED GDELT requests -- 429, 5xx, or transport error "
            "alike -- after which GDELT calls "
            "are SKIPPED outright (no sleep, no request) for "
            "GDELT_COOLDOWN_SECONDS. This is what stops an "
            "already-throttled IP from turning a long backfill into hours of "
            "certain-to-fail requests while the other sentiment sources "
            "starve for wall-clock budget. Counting transport errors too is "
            "deliberate: measured 2026-07-29, GDELT stopped 429-ing and started "
            "read-timing-out instead, and a 429-only breaker left a 26-window "
            "backfill grinding at 10s per window for the same zero result. A "
            "single served response "
            "clears the count and any open cooldown. 0 disables the cooldown."
        ),
    )
    GDELT_COOLDOWN_SECONDS: float = Field(
        default=300.0,
        description=(
            "How long the GDELT cooldown stays open once "
            "GDELT_COOLDOWN_THRESHOLD consecutive failed "
            "requests have been seen. Affects GDELT only -- every other "
            "sentiment source keeps running normally throughout."
        ),
    )
    GDELT_COOLDOWN_BACKOFF_FACTOR: float = Field(
        default=2.0,
        ge=1.0,
        description=(
            "Growth factor of the GDELT cooldown across consecutive openings: "
            "the nth opening in a row (a probe after an expired cooldown "
            "failed again) lasts GDELT_COOLDOWN_SECONDS * factor**(n-1), "
            "capped at GDELT_COOLDOWN_MAX_SECONDS. The count restarts when the "
            "host is trusted again (GDELT_COOLDOWN_CLEAR_SUCCESSES successes in "
            "a row). With an hourly cycle this stops every cycle from paying "
            "one more read timeout at a host that failed last cycle too. "
            "1.0 keeps the fixed cooldown."
        ),
    )
    GDELT_COOLDOWN_MAX_SECONDS: float = Field(
        default=21600.0,
        gt=0.0,
        description=(
            "Upper bound, in seconds (default 6 h), on one escalated GDELT "
            "cooldown (see GDELT_COOLDOWN_BACKOFF_FACTOR). At the cap GDELT is "
            "probed with a single request about every six hours. A value "
            "below GDELT_COOLDOWN_SECONDS never shortens the first cooldown."
        ),
    )
    YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR: float = Field(
        default=2.0,
        ge=1.0,
        description=(
            "Growth factor of the Yahoo RSS HTTP 429 cooldown across "
            "consecutive openings: the nth opening in a row lasts 300 s * "
            "factor**(n-1), capped at YAHOO_RSS_COOLDOWN_MAX_SECONDS. After a "
            "cooldown expires ONE probe request goes out and a 429 on it "
            "re-opens the longer cooldown at once; any served request restarts "
            "the escalation. 1.0 keeps the fixed 300 s cooldown."
        ),
    )
    YAHOO_RSS_COOLDOWN_MAX_SECONDS: float = Field(
        default=21600.0,
        gt=0.0,
        description=(
            "Upper bound, in seconds (default 6 h), on one escalated Yahoo "
            "RSS 429 cooldown (see YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR)."
        ),
    )
    GDELT_COOLDOWN_CLEAR_SUCCESSES: int = Field(
        default=2,
        ge=1,
        description=(
            "Consecutive served GDELT responses needed before a tripped "
            "cooldown is fully cleared. Once GDELT_COOLDOWN_SECONDS expires "
            "requests resume on probation: any single failure during "
            "probation re-opens the cooldown at once, and only this many "
            "successes in a row restore the normal "
            "GDELT_COOLDOWN_THRESHOLD-failures-to-trip behaviour. Stops one "
            "lucky response in the middle of a 429 storm from re-arming the "
            "full failure budget. 1 restores the old one-success-clears rule."
        ),
    )
    GDELT_REQUEST_TIMEOUT_SECONDS: float = Field(
        default=20.0,
        gt=0.0,
        description=(
            "Read timeout, in seconds, for every GDELT DOC API request "
            "(GDELTSource's artlist windows and GDELTVolumeSource's "
            "timelinevol sector calls); the connect timeout (which also "
            "covers the TLS handshake) is a fixed 20 s. Measured 2026-12-20: "
            "GDELT takes 10-16 s end to end (a 10-12 s TLS handshake, then "
            "1-3 s to the first byte), so a value well under that fails "
            "every request. A host that is not serving us is bounded by the "
            "cooldown breaker (one probe per cooldown expiry), not by this "
            "value."
        ),
    )
    SENTIMENT_INGESTION_HWM_OVERLAP_HOURS: float = Field(
        default=24.0,
        ge=0.0,
        description=(
            "Overlap, in hours, behind each (symbol, source) fetch mark: "
            "for GDELT the persisted fetched-through interval in "
            "sentiment_fetch_coverage (gaps left by a truncated fetch are "
            "re-requested); for other sources the newest as_of already "
            "archived in sentiment_ingestion_audit "
            "-- when CompositeSentimentSource.fetch_all() narrows a source's "
            "fetch window. Each source is asked only for documents since "
            "max(lookback start, mark - this overlap), so a cycle re-fetches "
            "a short overlap instead of the whole "
            "SENTIMENT_INGESTION_LOOKBACK_DAYS window. The overlap catches "
            "late-indexed articles (GDELT seendate lag) and clock skew; "
            "already-archived documents in it are skipped by the UNIQUE "
            "doc_key. Only used when the caller passes no explicit since "
            "(scripts/backfill_sentiment_history.py does, and is unaffected)."
        ),
    )
    SENTIMENT_DESENTENCIZE_ENABLED: bool = Field(
        default=False,
        description=(
            "When True, ingested document text has periods replaced with "
            "semicolons before FinBERT scoring (a real but marginal trick to "
            "discourage sentence-boundary truncation on run-on social posts). "
            "Off by default: it can corrupt numerics ($4.50), cashtags "
            "($AAPL), and abbreviations (U.S.) -- see "
            "tests/test_sentiment_sources.py's desentencize-safety cases "
            "before enabling."
        ),
    )
    STOCKTWITS_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for data/sentiment_sources.py's StockTwitsSource "
            "(free, uncredentialed -- no OAuth "
            "registration needed). False (the default) is a complete "
            "no-op: no StockTwits request is attempted. Also requires "
            "'stocktwits' to be added to SENTIMENT_SOURCES -- this flag "
            "alone does not add it to the fan-out list, matching "
            "EDGAR_FULLTEXT_ENABLED's own two-gate pattern (a feature "
            "flag plus a source/form membership check). StockTwits' "
            "public endpoint has tightened over time and may rate-limit "
            "or require auth in some deployments; a failed request "
            "degrades to no documents this cycle."
        ),
    )
    EDGAR_USER_AGENT: str = Field(
        default="",
        description=(
            "User-Agent header sent with every SEC EDGAR request, per SEC's "
            "fair-access policy (must identify the requester, e.g. "
            "'Company Name admin@example.com'). Empty disables EdgarSource "
            "rather than send a non-compliant request that risks an IP block."
        ),
    )
    EDGAR_COOLDOWN_THRESHOLD: int = Field(
        default=3,
        description=(
            "Consecutive FAILED data/edgar_fundamentals.py requests -- a "
            "429/5xx HTTPError or a transport error (refused/reset "
            "connection, DNS failure, timeout), as in data/fmp_client.py -- "
            "after which EDGAR calls (get_cik, "
            "fetch_companyfacts) are SKIPPED outright for "
            "EDGAR_COOLDOWN_SECONDS, mirroring "
            "GDELT_COOLDOWN_THRESHOLD/FMP_COOLDOWN_THRESHOLD's pattern -- "
            "this fetcher previously had the in-process/cross-process "
            "spacing throttle but no breaker at all (docs/"
            "module_efficiency_redundancy_audit.md's F8), so an "
            "already-throttled or blocked IP could turn a backfill into "
            "hours of certain-to-fail requests. A single served response "
            "(any status code -- get_cik/fetch_companyfacts already degrade "
            "gracefully on a non-2xx via their existing broad except) clears "
            "the count and any open cooldown. 0 disables the cooldown, "
            "reproducing the pre-breaker behavior exactly."
        ),
    )
    EDGAR_COOLDOWN_SECONDS: float = Field(
        default=300.0,
        description=(
            "How long the EDGAR cooldown stays open once "
            "EDGAR_COOLDOWN_THRESHOLD consecutive failed requests have been "
            "seen. Matches GDELT_COOLDOWN_SECONDS's default. Also how long "
            "get_cik remembers a failed company_tickers.json download "
            "before asking SEC again."
        ),
    )
    SENTIMENT_MAX_DOCUMENTS_PER_CYCLE: int = Field(
        default=2000,
        description=(
            "Per-cycle document budget shared across all symbols in "
            "CompositeSentimentSource -- the 'bounded queue with backpressure' "
            "this pipeline runs locally instead of a distributed queue. Once "
            "reached, lower-priority sources (social feeds) are skipped for "
            "the remainder of the cycle while higher-priority sources "
            "(EDGAR) keep running; never touches order/broker code "
            "under any pressure condition."
        ),
    )
    YAHOO_RSS_MIN_REFETCH_HOURS: float = Field(
        default=24.0,
        ge=0.0,
        description=(
            "Hours before the Yahoo RSS headline feed is requested again for "
            "the same symbol (default 24: about once a day per symbol, since "
            "2026-12-01; before it every symbol was fetched every hourly "
            "cycle and Yahoo answered HTTP 429). The time of the last "
            "successful, archived fetch is persisted in sentiment_fetch_coverage, "
            "so it survives a daemon restart. 0 = every cycle (the old behaviour). "
            "Other sentiment sources are unaffected."
        ),
    )
    YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE: int = Field(
        default=20,
        ge=0,
        description=(
            "Most symbols whose Yahoo RSS feed is requested in one ingestion "
            "cycle (default 20; with hourly cycles over 16 h that covers ~320 "
            "symbols a day). Due symbols are taken stalest first when the "
            "caller announces the cycle's symbols (CompositeSentimentSource."
            "plan_cycle), otherwise first come. 0 = no cap. Only counts when "
            "YAHOO_RSS_MIN_REFETCH_HOURS is above 0."
        ),
    )
    SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE: float = Field(
        default=60.0,
        description=(
            "Hard wall-clock ceiling (seconds) for CompositeSentimentSource's "
            "entire per-cycle ingestion run (set via reset_cycle(), checked in "
            "fetch_all()). A single unreachable/slow host can otherwise stack "
            "up its per-request timeout across every remaining symbol with no "
            "overall ceiling -- once this budget elapses, ingestion is skipped "
            "for the rest of the cycle (fails fast and moves on) rather than "
            "stalling the whole pipeline refresh."
        ),
    )
    SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE: float = Field(
        default=0.5,
        gt=0.0,
        le=1.0,
        description=(
            "Fraction (0 < x <= 1) of SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE "
            "after which EdgarSource stops starting new SEC submissions "
            "downloads for the rest of the cycle. Cache hits are still served "
            "(no network) and fmp_news / yahoo_rss keep polling, so the "
            "symbols after the cut keep their cheap sources. Without it a "
            "cold 4 h submissions cache (~65 SEC downloads serialized on the "
            "0.15 s EDGAR throttle) spent the whole 60 s budget and every "
            "later symbol lost ALL sources "
            "(docs/known_issues/edgar_sentiment_budget_starvation_2026_12.md). "
            "1.0 lets EDGAR use the whole budget (the per-source deadline "
            "check still applies)."
        ),
    )
    SENTIMENT_CIRCUIT_BREAKER_THRESHOLD: int = Field(
        default=3,
        description=(
            "Consecutive failures (timeout/connection error) for a single "
            "source within one cycle before CompositeSentimentSource trips a "
            "circuit breaker and skips that source for the rest of the cycle "
            "-- avoids re-attempting a source that's clearly down (e.g. an "
            "unreachable host) for every remaining symbol in the universe."
        ),
    )

    # --- AI-Assisted Credibility Filtering (Sentiment Pipeline Phase 2 PR2,
    # signals/credibility.py) ---
    # Replaces the hardcoded S_verification=1.0 placeholder with a real,
    # budget-bounded LLM check for documents whose HEURISTIC credibility
    # composite (S_authority + S_humanity) falls in a borderline band --
    # clearly-trusted or clearly-bot-flagged documents never pay the LLM
    # cost, and institutional sources (fmp_news/yahoo_rss/gdelt/edgar) are
    # skipped entirely. Opt-in, default False -- preserves today's exact
    # S_verification=1.0-for-everyone behavior, matching the
    # FORECAST_USE_GARCH_SIGMA opt-in convention.
    SENTIMENT_LLM_VERIFICATION_ENABLED: bool = Field(
        default=False,
        description=(
            "When True, signals/credibility.py's score_documents() calls an "
            "LLM (via llm/providers.py's LLMProvider.call_structured -- the "
            "same soft-fail contract as every other LLM integration in this "
            "codebase, CONSTRAINT #6) to verify documents whose heuristic "
            "credibility composite falls in "
            "[SENTIMENT_LLM_VERIFICATION_BORDERLINE_LOW, "
            "SENTIMENT_LLM_VERIFICATION_BORDERLINE_HIGH]. False (the "
            "default) is a complete no-op: every document's S_verification "
            "stays the hardcoded 1.0 placeholder, byte-identical to "
            "pre-PR2 behavior. Requires "
            "SENTIMENT_LLM_VERIFICATION_PROVIDER to also be set to a real "
            "provider ('claude'/'gemini'/'openai') and that provider's API "
            "key to be configured -- otherwise still a no-op."
        ),
    )
    SENTIMENT_LLM_VERIFICATION_PROVIDER: str = Field(
        default="none",
        description=(
            "Which LLMProvider backs sentiment-document verification -- "
            "'claude' | 'gemini' | 'openai' | 'none'. 'none' (the default) "
            "disables the LLM call even when "
            "SENTIMENT_LLM_VERIFICATION_ENABLED is True. Resolved by "
            "llm.router.get_sentiment_verification_provider(), mirroring "
            "OPAL_RESEARCH_PROVIDER's flexible-routing shape."
        ),
    )
    SENTIMENT_LLM_VERIFICATION_MAX_CALLS_PER_CYCLE: int = Field(
        default=25,
        description=(
            "Per-batch cap on real LLM calls made by "
            "signals.credibility.score_documents(). Once reached, remaining "
            "borderline documents silently fall back to the S_verification="
            "1.0 placeholder rather than blocking ingestion -- the same "
            "'bounded queue with backpressure' philosophy as "
            "SENTIMENT_MAX_DOCUMENTS_PER_CYCLE. A doc_hash cache hit does "
            "NOT count against this budget."
        ),
    )
    SENTIMENT_LLM_VERIFICATION_BORDERLINE_LOW: float = Field(
        default=0.3,
        description=(
            "Lower bound (inclusive) of the heuristic credibility-composite "
            "band ((S_authority + S_humanity) / 2) that qualifies a document "
            "for LLM verification. Documents scoring below this are already "
            "clearly low-trust (bot-like/low-authority) -- an LLM call would "
            "not change the outcome, so it is skipped to control cost."
        ),
    )
    SENTIMENT_LLM_VERIFICATION_BORDERLINE_HIGH: float = Field(
        default=0.7,
        description=(
            "Upper bound (inclusive) of the heuristic credibility-composite "
            "band ((S_authority + S_humanity) / 2) that qualifies a document "
            "for LLM verification. Documents scoring above this are already "
            "clearly high-trust -- an LLM call would not change the "
            "outcome, so it is skipped to control cost."
        ),
    )

    # --- Sentiment/attention data source scaffolding (Sentiment Pipeline
    # Phase 4 groundwork) ---
    # Configuration surface for four follow-on sources/features that are not
    # yet implemented as of this commit: a Google News RSS SentimentSource, an
    # EDGAR full-text-search (EFTS) extension to the existing 8-K-only EdgarSource,
    # a GDELT-based cross-sectional "Sector Heat Factor" attention signal, and a
    # Wikipedia-pageviews (+ optional pytrends) attention signal. Every field
    # below defaults to a value that preserves today's exact behavior -- nothing
    # new is enabled, fetched, or computed until a follow-on branch both wires
    # the consuming code AND an operator opts in via .env, matching this file's
    # existing SENTIMENT_INGESTION_ENABLED/EDGAR_USER_AGENT opt-in conventions.
    GOOGLE_NEWS_LOOKBACK_WINDOW: str = Field(
        default="7d",
        description=(
            "Lookback window passed as Google News RSS's `when:` query "
            "parameter (e.g. 'https://news.google.com/rss/search?q=...+when:7d'). "
            "Accepts Google News' own shorthand ('1h', '1d', '7d', ...). "
            "Has no effect until a Google News SentimentSource is added to "
            "data/sentiment_sources.py and 'google_news' is added to "
            "SENTIMENT_SOURCES."
        ),
    )
    EDGAR_FULLTEXT_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the SEC EDGAR full-text search (EFTS) "
            "additions to EdgarSource -- fetching and chunking 10-K/10-Q "
            "filing text (per EDGAR_FULLTEXT_FORMS), not just the existing "
            "8-K RSS feed. False (the default) is a complete no-op: the "
            "existing 8-K-only RSS path in EdgarSource is completely "
            "unaffected by this flag either way and keeps running whenever "
            "'edgar' is enabled in SENTIMENT_SOURCES. Set True only once the "
            "EFTS ingestion code exists downstream."
        ),
    )
    EDGAR_FULLTEXT_FORMS: str = Field(
        default="8-K,10-K,10-Q",
        description=(
            "Comma-separated SEC form types the EDGAR full-text search "
            "additions request from EFTS when EDGAR_FULLTEXT_ENABLED is "
            "True. Mirrors the SENTIMENT_SOURCES fan-out-list convention."
        ),
    )
    EDGAR_FULLTEXT_CHUNK_TOKENS: int = Field(
        default=512,
        description=(
            "Maximum tokens per filing-text chunk when the EDGAR full-text "
            "search additions split a long 10-K/10-Q into pieces for FinBERT "
            "scoring (FinBERT's own input window is far smaller than a full "
            "filing). Only consulted once EDGAR_FULLTEXT_ENABLED is True."
        ),
    )
    SECTOR_HEAT_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the GDELT article-volume-based 'Sector Heat "
            "Factor' attention feature (cross-sectional news-volume z-score "
            "per sector). False (the default) is a complete no-op: no GDELT "
            "query is attempted and Sector_Heat_Factor stays NaN in "
            "config.COLUMN_SCHEMA. Independent of SENTIMENT_SOURCES' "
            "existing 'gdelt' entry, which feeds per-document sentiment "
            "ingestion, not this aggregate attention signal."
        ),
    )
    SECTOR_HEAT_SMOOTHING_SIGMA: float = Field(
        default=1.0,
        description=(
            "Gaussian smoothing sigma applied to the raw daily GDELT "
            "article-volume series before computing the Sector Heat Factor "
            "-- higher values smooth out more day-to-day noise at the cost "
            "of responsiveness. Only consulted once SECTOR_HEAT_ENABLED is "
            "True."
        ),
    )
    SECTOR_HEAT_LOOKBACK_DAYS: int = Field(
        default=7,
        description=(
            "Calendar days of GDELT article-volume history used to compute "
            "each cycle's Sector Heat Factor. Only consulted once "
            "SECTOR_HEAT_ENABLED is True."
        ),
    )
    SECTOR_HEAT_CACHE_TTL_SECONDS: float = Field(
        default=21600.0,
        ge=0.0,
        description=(
            "How long compute_sector_heat_factors() reuses a sector's "
            "computed heat value (keyed by sector, lookback, sigma and the "
            "US/Eastern date) instead of re-querying GDELT. The factor is a "
            "smoothed daily article-volume series, so it moves little within "
            "a day while each sector costs one throttled GDELT call per "
            "cycle. Only real finite values are cached; a failed or empty "
            "sector is retried next cycle. 0 disables the cache."
        ),
    )
    SECTOR_HEAT_MAX_SECONDS_PER_CYCLE: float = Field(
        default=120.0,
        ge=0.0,
        description=(
            "Wall-clock budget for the Sector Heat Factor's GDELT calls in one "
            "cycle. compute_sector_heat_factors() stops starting new GDELT "
            "calls once it is spent (each call's throttle wait, retry sleep "
            "and request are also clamped to it), and a sector it did not "
            "reach stays NaN for the cycle. Cached sectors are still served. "
            "The default fits ~11 sectors at the 5 s GDELT spacing. 0 means "
            "no budget (the old unbounded behaviour). Only consulted once "
            "SECTOR_HEAT_ENABLED is True."
        ),
    )

    # --- Sector Selection Heat (data/sector_selection_heat.py) ---
    # A DIFFERENT feature from SECTOR_HEAT_* above despite the name overlap
    # -- see docs/signals/sector_heat_factor.md's "Two features, one name"
    # section and docs/signals/sector_selection.md. This one drives
    # semantic Related Sector Selection's ranking coefficient (cosine
    # similarity x this Gaussian-response heat term), not the
    # Sector_Heat_Factor dashboard column.
    SECTOR_SELECTION_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the semantic Related Sector Selection "
            "feature's Gaussian-response Sector Heat term "
            "(data.sector_selection_heat.compute_spec_sector_heat). False "
            "(the default) is a complete no-op: no sentiment_ingestion_audit "
            "read is attempted. Independent of SECTOR_HEAT_ENABLED."
        ),
    )
    SECTOR_SELECTION_HEAT_LOOKBACK_DAYS: int = Field(
        default=22,
        description=(
            "Trailing TRADING days (weekdays only -- no holiday calendar, "
            "same documented limitation as "
            "HistoricalStore.resolve_trading_day) of sentiment_ingestion_"
            "audit news+comment volume summed per candidate sector before "
            "min-max normalization. 22 trading days matches the "
            "MDPI-methodology lookback this feature is modeled on. Only "
            "consulted once SECTOR_SELECTION_ENABLED is True."
        ),
    )
    SECTOR_SELECTION_HEAT_A: float = Field(
        default=0.8,
        description=(
            "Gaussian amplitude 'a' in SHF = a * exp(-(x-b)^2 / (2c^2)), "
            "where x is the min-max-normalized combined news+review volume "
            "across candidate sectors. Empirically calibrated in the "
            "source methodology; kept as a setting rather than a literal "
            "so a future recalibration doesn't require a code change."
        ),
    )
    SECTOR_SELECTION_HEAT_B: float = Field(
        default=1.0,
        description="Gaussian center 'b' in SHF = a * exp(-(x-b)^2 / (2c^2)).",
    )
    SECTOR_SELECTION_HEAT_C: float = Field(
        default=0.6,
        description="Gaussian width 'c' in SHF = a * exp(-(x-b)^2 / (2c^2)).",
    )
    SECTOR_SIMILARITY_EMBEDDER: str = Field(
        default="sbert",
        description=(
            "Embedding backend for Related Sector Selection's semantic-"
            "similarity term ('sbert' | 'openai' | 'none'). 'sbert' (the "
            "default) uses a local sentence-transformers model -- see "
            "SECTOR_SIMILARITY_MODEL -- with zero network calls and zero "
            "marginal API cost, matching this codebase's free-first, local-"
            "model posture (local FinBERT, embedded faiss). 'openai' routes "
            "through llm.router.get_sector_embedding_provider() instead "
            "(paid, network-dependent). 'none' disables the similarity term "
            "entirely -- every cosine_similarity is NaN. Only consulted "
            "once SECTOR_SELECTION_ENABLED is True."
        ),
    )
    SECTOR_SIMILARITY_MODEL: str = Field(
        default="sentence-transformers/all-MiniLM-L6-v2",
        description=(
            "Hugging Face model id loaded when SECTOR_SIMILARITY_EMBEDDER="
            "'sbert'. Requires the optional sentence-transformers package "
            "(requirements-optional.txt) -- absent, SBERT_AVAILABLE is "
            "False and every cosine_similarity degrades to NaN, never a "
            "fabricated value (CONSTRAINT #4)."
        ),
    )
    SECTOR_SIMILARITY_POOLING: str = Field(
        default="max",
        description=(
            "Pooling strategy applied to SBERT token embeddings ('max' | "
            "'mean'). 'max' matches the source methodology's specified "
            "max-pooling. NOTE: sentence-transformers/all-MiniLM-L6-v2 "
            "ships configured for MEAN pooling and was trained that way -- "
            "max-pooled output from this checkpoint is off-distribution. "
            "Kept as a setting (default 'max', spec-faithful) rather than "
            "silently substituting 'mean' so the difference is measurable, "
            "not assumed; see docs/signals/sector_selection.md."
        ),
    )
    SECTOR_SELECTION_TOP_N: int = Field(
        default=3,
        description=(
            "Default number of top-ranked related sectors selected per "
            "target symbol. The webapp Sector Selection panel's N slider "
            "overrides this per-request; this is only the engine/API "
            "default when no override is supplied."
        ),
    )
    SECTOR_SELECTION_W1: float = Field(
        default=0.4,
        description=(
            "Default news-volume weight, mirrored from the composite "
            "sentiment index S_t = w1*news + w2*review "
            "(signals/sentiment_index.py) for consistency, though Sector "
            "Selection's own ranking formula (cosine_similarity * SHF) "
            "does not currently consume w1/w2 directly -- reserved for the "
            "webapp panel's weight sliders per the source methodology's "
            "UI spec."
        ),
    )
    SECTOR_SELECTION_W2: float = Field(
        default=0.1,
        description="Default review-volume weight -- see SECTOR_SELECTION_W1.",
    )

    WIKIPEDIA_ATTENTION_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the Wikipedia-pageviews-based attention "
            "feature (per-symbol article pageview volume as a retail-"
            "attention proxy). False (the default) is a complete no-op: no "
            "Wikimedia Pageviews API call is attempted and Attention_Score "
            "stays NaN in config.COLUMN_SCHEMA."
        ),
    )
    WIKIPEDIA_ATTENTION_LOOKBACK_DAYS: int = Field(
        default=30,
        description=(
            "Calendar days of Wikipedia pageview history used to compute "
            "each cycle's attention baseline/z-score. Only consulted once "
            "WIKIPEDIA_ATTENTION_ENABLED is True."
        ),
    )
    PYTRENDS_ENABLED: bool = Field(
        default=False,
        description=(
            "Best-effort optional Google Trends overlay (via the unofficial "
            "'pytrends' library) on top of the Wikipedia-pageviews attention "
            "feature. False (the default) -- pytrends is an unmaintained, "
            "rate-limit-fragile scraper of an undocumented Google endpoint "
            "per the source research for this feature, so it must NEVER be "
            "load-bearing: any consumer of this flag must treat a pytrends "
            "failure/timeout as a soft-fail (CONSTRAINT #6) and fall back to "
            "Wikipedia-only attention scoring, never block or crash the "
            "pipeline on it."
        ),
    )
    ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE: float = Field(
        default=60.0,
        description=(
            "Hard wall-clock ceiling (seconds) for "
            "compute_attention_scores_for_universe()'s entire per-cycle loop "
            "over the symbol universe. Mirrors "
            "SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE for the identical risk "
            "shape: a slow/unreachable Wikipedia Pageviews endpoint can "
            "otherwise stack its per-request timeout across every remaining "
            "symbol with no overall ceiling -- once this budget elapses, "
            "every remaining symbol degrades to NaN (never fabricated) for "
            "the rest of the cycle instead of continuing to attempt fetches. "
            "Only consulted once WIKIPEDIA_ATTENTION_ENABLED is True."
        ),
    )
    ATTENTION_CIRCUIT_BREAKER_THRESHOLD: int = Field(
        default=3,
        description=(
            "Consecutive no-score outcomes (exception or NaN) within one "
            "compute_attention_scores_for_universe() cycle before Wikipedia "
            "(and the optional pytrends overlay) is skipped for the rest of "
            "that cycle's symbols -- avoids burning the wall-clock budget on "
            "a source that's clearly failing for every remaining symbol. "
            "Mirrors SENTIMENT_CIRCUIT_BREAKER_THRESHOLD. Only consulted once "
            "WIKIPEDIA_ATTENTION_ENABLED is True."
        ),
    )

    # --- Forecast Ensemble Skill Weighting (Tier 2.2) ---
    # Controls the rolling-window RMSE tracker that weights ARIMA / Monte Carlo /
    # Holt-Winters by inverse recent error rather than fixed fractions.
    # Persisted to forecast_errors table in quant_platform.db.
    FORECAST_SKILL_WEIGHTING_ENABLED: bool = Field(
        default=True,  # ships on (operator policy 2026-11-21)
        description=(
            "On by default. Activates inverse-RMSE skill-weighted multi-model forecast "
            "blending (ARIMA / Monte Carlo / Holt-Winters weighted by "
            "recent realized accuracy via forecasting.forecast_tracker.ForecastTracker). "
            "When False (the default) the static sector-preference blend is used "
            "unchanged — matching the FORECAST_USE_GARCH_SIGMA opt-in convention. "
            "IMPORTANT (2026-09 fix, see docs/known_issues/"
            "forecast_available_coupled_to_skill_weighting_flag.md): this flag gates "
            "ONLY the skill-weighted BLENDING read-back "
            "(ForecastTracker.get_skill_weights), NOT whether a ForecastTracker is "
            "attached at all. A ForecastTracker is now always threaded into every "
            "ForecastingEngine construction (main_orchestrator.py, engine/advisory.py, "
            "pipeline/production_steps.py) regardless of this flag, so "
            "record_forecasts/update_actuals — and therefore "
            "ForecastTracker.get_covered_symbols()/forecast_available telemetry "
            "surfaced by GET /data/sync-report — reflect real per-cycle forecast "
            "coverage on every deployment, not only ones with this flag on. Before "
            "this fix, the one flag also silently gated recording itself, so "
            "forecast_errors stayed empty and forecast_available reported False for "
            "every symbol whenever this flag was left at its default. When True, a "
            "persistent ForecastTracker is threaded into every ForecastingEngine "
            "construction, self-provisioning its forecast_errors table in "
            "quant_platform.db (no migration required)."
        ),
    )
    FORECAST_SKILL_WINDOW_DAYS: int = Field(
        default=180,
        description=(
            "Rolling window (calendar days) over which per-model RMSE is computed "
            "for inverse-skill forecast blending. Increase for stability; decrease "
            "for faster adaptation. Cold-start equal weighting applies when fewer "
            "than FORECAST_SKILL_MIN_OBS completed observations exist. MUST exceed "
            "the max forecast horizon (90d): a 'completed' row for horizon 90 needs "
            "forecast_ts ≤ now-90d (the full horizon must elapse before "
            "ForecastTracker.update_actuals actualizes it — see "
            "docs/known_issues/forecast_tracker_early_actualization.md), while the "
            "window only counts forecast_ts ≥ now-WINDOW; with WINDOW=60 those two "
            "bands are mutually exclusive so h=60/h=90 could never warm up. 180 "
            "gives every horizon a real eligibility band. Since 2026-11-19 this is "
            "a floor: per horizon the lookback widens to (FORECAST_SKILL_MIN_OBS+1)*h "
            "trading days so it can hold MIN_OBS non-overlapping outcomes."
        ),
    )
    FORECAST_SKILL_MIN_OBS: int = Field(
        default=30,
        description=(
            "Minimum number of NON-overlapping completed h-day outcomes per model "
            "(forecast days at least h business days apart, one row per US/Eastern "
            "day) before skill-based weighting activates. Below this threshold, "
            "all models receive equal weight (cold-start fallback). Raw daily rows "
            "overlap and are not independent (2026-11-19 review, finding 12)."
        ),
    )

    # --- Macro Regime Gate (execution/risk_gate.py + gui/ Observability tab) ---
    # When True (default), the macro kill-switch check in PreTradeRiskGate blocks
    # all new BUY orders whenever MacroEconomicDTO.killSwitch is True (i.e. Sahm
    # Rule ≥ 0.5 OR VIX > 30 OR credit spread > 6%).  Setting False disables the
    # veto so technical signals can run freely — useful when idiosyncratic
    # volatility triggers a false-positive systemic alarm.
    #
    # WARNING: disabling this gate bypasses recession/credit-event protection.
    # The GUI Observability tab shows a persistent warning banner when it is off.
    # Always re-enable before deploying to live trading (preflight_check.py
    # raises if MACRO_REGIME_GATE_ENABLED=false AND PAPER_TRADING=false).
    MACRO_REGIME_GATE_ENABLED: bool = Field(
        default=True,
        description=(
            "When True, MacroEconomicDTO.killSwitch vetoes new BUY orders during "
            "RECESSION/CREDIT EVENT regimes. Set False to let technical signals "
            "run without macro override (idiosyncratic-volatility hybrid mode)."
        ),
    )

    # --- Signal module enable/disable (gui/ command center, signals/aggregator.py) ---
    # Names of signal modules that the operator has disabled (e.g. via the GUI
    # Strategy Matrix tab). SignalAggregator.aggregate() skips any module whose
    # name appears here — its weighted contribution is dropped from final_score
    # exactly like a regime-gated module, and it does not affect the
    # meta_label_composite. An empty list (the default) reproduces the legacy
    # behavior where every registered module contributes. Persisted to .env as a
    # JSON array (e.g. DISABLED_SIGNAL_MODULES=["rsi2_mean_reversion"]) so the
    # choice survives across launches and is honored by BOTH orchestrators.
    DISABLED_SIGNAL_MODULES: list[str] = Field(
        default_factory=list,
        description=(
            "Signal module names to exclude from SignalAggregator.aggregate(). "
            "JSON array in .env, e.g. [\"rsi2_mean_reversion\"]. Empty = all active."
        ),
    )

    # --- Pilots (pilots/ package, api/pilots_api.py) ---
    # Stockpy's own signal-module weight-blends packaged as copyable "Pilots".
    # A Pilot's holdings are derived purely from the persisted
    # output/state_snapshot.json signals[] (re-blending each module's raw score
    # under the Pilot's custom weight vector — no engine imports on the read
    # path). PILOTS_TOP_N caps the number of names any single Pilot advertises /
    # surfaces, so the Pilot-detail holdings list stays bounded.
    PILOTS_TOP_N: int = Field(
        default=20,
        description=(
            "Maximum number of top-scoring holdings a single Pilot surfaces "
            "(pilots/scoring.py::pilot_holdings). Positive scores only, "
            "normalized to target weights before the top-N cut."
        ),
    )
    # Master switch for the Pilots API's brokerage-credential intake endpoints
    # (api/pilots_api.py POST /brokerage/connect, /brokerage/disconnect —
    # see data/brokerage_credentials.py). Default False: credential intake over
    # HTTP is a deliberate departure from this project's normal hand-edit-.env
    # posture, so it must be explicitly opted into. GUI-writable (added to
    # shared/env_io.py's ALLOWED_KEYS by operator decision) — the endpoints remain
    # gated by TWO further independent checks: FOLLOW_API_TOKEN (fail-closed
    # command token, reused from the follow write-path) and a loopback-only
    # check, so flipping this flag alone is not sufficient to enable intake.
    BROKERAGE_CONNECT_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables the Pilots API's brokerage-credential connect/disconnect "
            "endpoints. On by default; also requires FOLLOW_API_TOKEN and a "
            "loopback (127.0.0.1) request."
        ),
    )
    # Master switch for the Pilots API's Data & Automation WRITE endpoints
    # (api/pilots_api.py PUT /automation/schedule/interval, POST /automation/resume
    # — see the Data & Automation plan). Default False. GUI-writable (added to
    # shared/env_io.py's ALLOWED_KEYS 2026-08-08 by operator decision — carries no
    # secret material; also a settings_keysets.DANGEROUS_KEYS member, requiring
    # typed confirmation on write regardless of editor) — the endpoint remains
    # gated by FOLLOW_API_TOKEN independently of this flag. Deliberately
    # does NOT gate POST /automation/run or POST /automation/pause — those already
    # sit behind require_command_token alone, matching the existing
    # POST /pilots/{id}/follow precedent (which writes an order queue under
    # FOLLOW_API_TOKEN alone, no master flag); gating a run trigger or pause more
    # strictly than the most sensitive endpoint already shipped would invert the
    # risk ordering. Reserved for the two writes with a real persistence/rollback
    # cost: an .env edit and re-enabling live order submission.
    AUTOMATION_WRITES_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables PUT /automation/schedule/interval and POST /automation/resume "
            "on the Pilots API. On by default; also requires FOLLOW_API_TOKEN. "
            "GUI-writable by operator decision (2026-08-08) — the endpoint "
            "remains gated by FOLLOW_API_TOKEN regardless. POST /automation/run "
            "and /automation/pause are NOT gated by this flag "
            "(require_command_token alone, matching the follow write-path's "
            "existing risk posture)."
        ),
    )
    # Master switch for the Pilots API's Strategy Matrix WRITE endpoint
    # (api/pilots_api.py PUT /strategy/modules — signal weights + disabled-module
    # set -> .env). A DEDICATED flag, not AUTOMATION_WRITES_ENABLED: that flag was
    # scoped to the daemon interval and kill-switch resume; signal-weight tuning
    # changes WHAT THE PLATFORM RECOMMENDS and must not ride in on it. Default
    # False. GUI-writable (added to shared/env_io.py's ALLOWED_KEYS 2026-08-08 by
    # operator decision — carries no secret material; also a
    # settings_keysets.DANGEROUS_KEYS member, requiring typed confirmation on
    # write regardless of editor), and also requires FOLLOW_API_TOKEN.
    # GET /strategy/matrix is read-only and NOT gated by this flag
    # (require_read_token alone, matching GET /brokerage/status).
    STRATEGY_WRITES_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables PUT /strategy/modules on the Pilots API (signal weights + "
            "disabled-module set -> .env). On by default; also requires "
            "FOLLOW_API_TOKEN. GUI-writable by operator decision (2026-08-08) — "
            "the endpoint remains gated by FOLLOW_API_TOKEN regardless, so "
            "signal tuning cannot ride in on AUTOMATION_WRITES_ENABLED."
        ),
    )
    # Master switch for the Pilots API's AI Control Center WRITE endpoint
    # (api/pilots_api.py PUT /llm/setting — LLM capability toggles + provider
    # selection -> .env). A DEDICATED flag, not AUTOMATION_WRITES_ENABLED or
    # STRATEGY_WRITES_ENABLED: those were scoped to the daemon interval/kill-switch
    # resume and to signal-weight tuning respectively — flipping an AI capability
    # (which provider narrates a rationale, whether the Gravity AI runner or Opal
    # research agent can fire) is its own risk class and must not ride in on
    # either. Default False. GUI-writable (added to shared/env_io.py's ALLOWED_KEYS
    # 2026-08-08 by operator decision — carries no secret material; also a
    # settings_keysets.DANGEROUS_KEYS member, requiring typed confirmation on
    # write regardless of editor), and also requires FOLLOW_API_TOKEN.
    # GET /llm/status is read-only and NOT gated by this flag (require_read_token
    # alone, matching GET /brokerage/status and GET /strategy/matrix).
    LLM_WRITES_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables PUT /llm/setting on the Pilots API (LLM capability toggles + "
            "provider selection -> .env). On by default; also requires "
            "FOLLOW_API_TOKEN. GUI-writable by operator decision (2026-08-08) — "
            "the endpoint remains gated by FOLLOW_API_TOKEN regardless, so "
            "AI-capability writes cannot ride in on AUTOMATION_WRITES_ENABLED or "
            "STRATEGY_WRITES_ENABLED."
        ),
    )
    # Master switch for the Pilots API's Agentic Trading Discovery WRITE endpoint
    # (api/pilots_api.py PUT /agentic/scan-config -> output/scan_configs.json, read
    # by the .claude/skills/agentic-discovery/ Claude Code skill). A DEDICATED flag,
    # not AUTOMATION_WRITES_ENABLED/STRATEGY_WRITES_ENABLED/LLM_WRITES_ENABLED: this
    # changes WHAT THE AGENT DISCOVERS (which symbols get scanned and fed toward the
    # gated order queue), its own risk class, and must not ride in on any of those.
    # Default False; GUI-writable (added to shared/env_io.py's ALLOWED_KEYS by operator
    # decision) — the endpoint remains gated by FOLLOW_API_TOKEN independently of
    # this flag. GET /agentic/status and GET /agentic/discovery are read-only
    # and NOT gated by this flag (require_read_token alone, matching GET
    # /brokerage/status, GET /strategy/matrix, and GET /llm/status).
    AGENTIC_DISCOVERY_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables PUT /agentic/scan-config on the Pilots API (Robinhood broker-scan "
            "config -> output/scan_configs.json, consumed by the agentic-discovery "
            "skill). On by default; also requires FOLLOW_API_TOKEN."
        ),
    )
    # Master switch for the Pilots API's general Settings Manager WRITE endpoint
    # (api/pilots_api.py PUT /settings/tunables -- the ~30+ non-secret runtime
    # tunables this editor owns, including KELLY_FRACTION/MAX_LEVERAGE/
    # DAILY_LOSS_LIMIT_PCT and other sizing/risk-gate/forecasting knobs). A
    # DEDICATED flag, not AUTOMATION_WRITES_ENABLED/STRATEGY_WRITES_ENABLED/
    # LLM_WRITES_ENABLED/AGENTIC_DISCOVERY_ENABLED: those were scoped to the
    # daemon interval/kill-switch resume, signal-weight tuning, AI-capability
    # selection, and discovery-scan configuration respectively — sizing and
    # risk-gate tunables are their own risk class (they change how large a
    # position gets and when the risk gate blocks an order, not just what gets
    # scanned or which LLM narrates) and must not ride in on any of those.
    # Mirrors AUTOMATION_WRITES_ENABLED / STRATEGY_WRITES_ENABLED /
    # LLM_WRITES_ENABLED exactly: default True. GUI-writable (added to
    # shared/env_io.py's ALLOWED_KEYS 2026-08-08 by operator decision — carries no
    # secret material; also a settings_keysets.DANGEROUS_KEYS member, requiring
    # typed confirmation on write regardless of editor), and also requires
    # FOLLOW_API_TOKEN. GET /settings/tunables is read-only and NOT gated by
    # this flag (require_read_token alone, matching GET /brokerage/status, GET
    # /strategy/matrix, GET /llm/status, and GET /agentic/status).
    GENERAL_SETTINGS_WRITES_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables PUT /settings/tunables on the Pilots API (general runtime "
            "tunables -- Kelly sizing, risk gate, forecasting, market data, "
            "runtime/ops -> .env). On by default; also requires "
            "FOLLOW_API_TOKEN. GUI-writable by operator decision (2026-08-08) — "
            "the endpoint remains gated by FOLLOW_API_TOKEN regardless, so "
            "sizing/risk-gate tuning cannot ride in on any other writes-enabled "
            "flag."
        ),
    )
    # RLHF Calibration Review Queue (rlhf_calibration_store.py) -- an AI trading
    # agent proposes a hypothetical PAPER trade (symbol/action/rationale/
    # confidence/technical-context) and a human operator rates it 1-5 stars
    # with an optional corrective comment. Entirely separate from real
    # trading: no capital, no broker, no TransactionsStore/BrokerBase/
    # OrderManager involvement (see that module's docstring for why mixing
    # hypothetical proposals into TransactionsStore would be dangerous).
    RLHF_CALIBRATION_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the RLHF Calibration Review Queue's write "
            "endpoints (POST /rlhf/proposals, POST /rlhf/proposals/{id}/review, "
            "POST /rlhf/export-sft). Paper-only -- no capital, broker, or "
            "execution risk -- so this ships active by default per this "
            "repo's 2026-08-03 convention that new admin/write capabilities "
            "default ON. Also requires FOLLOW_API_TOKEN at the endpoint "
            "level regardless of this flag's value."
        ),
    )
    RLHF_CALIBRATION_CONFIDENCE_THRESHOLD: float = Field(
        default=0.8,
        description=(
            "Confidence [0,1] at or above which a new proposal is "
            "auto-approved (skips mandatory human review) when "
            "RLHF_CALIBRATION_AUTO_APPROVE_ENABLED is True."
        ),
    )
    RLHF_CALIBRATION_AUTO_APPROVE_ENABLED: bool = Field(
        default=False,
        description=(
            "When True, a proposal whose confidence clears "
            "RLHF_CALIBRATION_CONFIDENCE_THRESHOLD is marked reviewed "
            "automatically (auto_approved=True, human_rating stays null -- "
            "never a fabricated rating) instead of waiting for a human. "
            "Default False: this changes what counts as 'reviewed' without a "
            "human in the loop, so it stays opt-in rather than defaulting on "
            "like RLHF_CALIBRATION_ENABLED."
        ),
    )
    RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED: bool = Field(
        default=False,
        description=(
            "When True, a proposal that receives a 5-star human_rating is "
            "automatically appended to the SFT JSONL export the moment the "
            "review is submitted, instead of requiring a separate "
            "POST /rlhf/export-sft call. Default False (opt-in)."
        ),
    )
    # Master switch for api/data_api.py's three on-demand AI generation endpoints
    # (POST /data/ai/commentary|chart|research/{symbol} -- Claude analyst note,
    # Gemini chart-vision read, Opal research brief). A DEDICATED flag, distinct
    # from LLM_COMMENTARY_ENABLED/OPAL_RESEARCH_ENABLED (those gate whether the
    # underlying CAPABILITY exists at all, originally for the Streamlit desktop
    # button only) and from GENERAL_SETTINGS_WRITES_ENABLED (an .env config
    # write, not a paid external API call). This flag instead gates whether
    # that capability is remotely TRIGGERABLE over HTTP at all: api/data_api.py
    # is fail-open by design (see its module docstring) when STATE_API_TOKEN is
    # unset -- the documented zero-config default -- so without this flag,
    # anyone able to reach the data API could trigger real, paid Claude/Gemini/
    # Opal calls the instant an operator turns on the Streamlit-side capability
    # flag for their own desktop use. Default False: nothing is remotely
    # triggerable until this is explicitly, separately opted into. GUI-writable
    # (added to shared/env_io.py's ALLOWED_KEYS 2026-08-08 by operator decision —
    # carries no secret material; also a settings_keysets.DANGEROUS_KEYS
    # member, requiring typed confirmation on write regardless of editor).
    # Turning it back to False (and restarting the data API process)
    # immediately stops all three endpoints (403), on top of each generator's
    # own existing capability flag as a second, independent kill switch.
    AI_GENERATION_API_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables POST /data/ai/{commentary,chart,research}/{symbol} on the "
            "Data API. On by default -- exposing paid Claude/Gemini/Opal calls "
            "over a fail-open HTTP API is its own risk/cost class, separate from "
            "the underlying capability being enabled in the platform. "
            "GUI-writable by operator decision (2026-08-08)."
        ),
    )
    # Master switch for the Pilots API's RAG query endpoint (POST /rag/query,
    # api/pilots_api.py -- wires agents/rag_orchestrator.py's run_rag_query()
    # into a real HTTP surface for the first time; that module previously had
    # no production caller at all). A DEDICATED flag, NOT
    # AI_GENERATION_API_ENABLED: that one's own description enumerates the
    # three specific /data/ai/* endpoints on the Data API it gates -- reusing
    # it here would silently widen what it controls beyond its documented
    # scope. Same risk class as AI_GENERATION_API_ENABLED (a paid external LLM
    # call, via llm/router.py::get_rationale_provider, reachable over an API
    # gated only by require_command_token otherwise), so it gets the same
    # fail-closed treatment: off by default. GUI-writable (added to
    # shared/env_io.py's ALLOWED_KEYS 2026-08-08 by operator decision — carries no
    # secret material; also a settings_keysets.DANGEROUS_KEYS member, requiring
    # typed confirmation on write regardless of editor).
    RAG_QUERY_API_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables POST /rag/query on the Pilots API (agents/rag_orchestrator.py's "
            "run_rag_query, calling a paid LLM provider). On by default -- see "
            "AI_GENERATION_API_ENABLED for the same risk-class reasoning. "
            "GUI-writable by operator decision (2026-08-08)."
        ),
    )
    # Master switch for the Pilots API's Macro Regime Gate WRITE endpoint
    # (api/pilots_api.py PUT /observability/macro-gate -- flips
    # MACRO_REGIME_GATE_ENABLED itself to .env). A DEDICATED flag, not
    # GENERAL_SETTINGS_WRITES_ENABLED/STRATEGY_WRITES_ENABLED/AUTOMATION_WRITES_ENABLED/
    # LLM_WRITES_ENABLED: this is not a sizing/forecasting
    # tunable riding alongside dozens of others -- it is THE operator-controlled
    # bypass for PreTradeRiskGate.macro_kill_switch_check (the recession/credit-event
    # BUY veto; see risk_gate.py). Disabling it, even accidentally via a shared
    # flag some unrelated feature also gates, would silently remove that veto. Its
    # own risk class, must not ride in on any sibling flag. Mirrors
    # GENERAL_SETTINGS_WRITES_ENABLED / STRATEGY_WRITES_ENABLED /
    # LLM_WRITES_ENABLED exactly: default True. GUI-writable (added to
    # shared/env_io.py's ALLOWED_KEYS 2026-08-08 by operator decision — carries no
    # secret material; also a settings_keysets.DANGEROUS_KEYS member, requiring
    # typed confirmation on write regardless of editor), and also requires
    # FOLLOW_API_TOKEN. Note MACRO_REGIME_GATE_ENABLED itself (the key this
    # endpoint writes) IS already in ALLOWED_KEYS -- the Streamlit GUI's
    # Observability tab has written it directly for a long time
    # (gui/panels/observability.py); this flag governs only whether the NEW
    # Pilots-API/webapp write path may do the same, it does not change the
    # target key's own GUI-writability. GET /observability/summary is
    # read-only and NOT gated by this flag (require_read_token alone, matching
    # every other GET here).
    MACRO_GATE_WRITES_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables PUT /observability/macro-gate on the Pilots API (flips "
            "MACRO_REGIME_GATE_ENABLED -> .env). On by default; also requires "
            "FOLLOW_API_TOKEN. GUI-writable by operator decision (2026-08-08) — "
            "the endpoint remains gated by FOLLOW_API_TOKEN regardless, so this "
            "recession/credit-event BUY-veto bypass cannot ride in on any other "
            "writes-enabled flag."
        ),
    )
    # Master switch for the Pilots API's on-demand brokerage-refresh endpoint
    # (api/pilots_api.py POST /brokerage/refresh -- forces a live Robinhood
    # re-login + account-snapshot fetch, bypassing the daily cache; the webapp/
    # API behind Settings -> Brokers' Refresh button, which replaced the retired
    # `python3 main.py --refresh-account` and the deleted Streamlit GUI's "Force
    # fresh login" checkbox on Live Inventory/Paper Monitor). A
    # DEDICATED flag, NOT BROKERAGE_CONNECT_ENABLED: that flag scopes credential
    # INTAKE (verifying and persisting NEW username/password) and clearing them
    # on disconnect: it does not receive any credential material and instead
    # re-uses whatever is already configured, but every call is still a real,
    # live network login against the operator's actual brokerage account and
    # must not ride in on a flag named for a different action. Mirrors
    # AUTOMATION_WRITES_ENABLED / STRATEGY_WRITES_ENABLED / LLM_WRITES_ENABLED /
    # GENERAL_SETTINGS_WRITES_ENABLED /
    # MACRO_GATE_WRITES_ENABLED exactly: default True. GUI-writable (added to
    # shared/env_io.py's ALLOWED_KEYS 2026-08-08 by operator decision — carries no
    # secret material; also a settings_keysets.DANGEROUS_KEYS member, requiring
    # typed confirmation on write regardless of editor), and also requires
    # FOLLOW_API_TOKEN and the same loopback-only check as /brokerage/connect
    # and /brokerage/disconnect. GET /brokerage/status and GET /portfolio
    # remain read-only and are NOT gated by this flag (require_read_token
    # alone).
    BROKERAGE_REFRESH_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables POST /brokerage/refresh on the Pilots API (forces a live "
            "Robinhood re-login + account-snapshot fetch, bypassing the daily "
            "cache). On by default; also requires FOLLOW_API_TOKEN and a "
            "loopback (127.0.0.1) request. GUI-writable by operator decision "
            "(2026-08-08) — the endpoint remains gated by FOLLOW_API_TOKEN and "
            "the loopback check regardless, so on-demand refresh cannot ride "
            "in on BROKERAGE_CONNECT_ENABLED (a different action: credential "
            "intake, not re-use of already-configured credentials)."
        ),
    )
    # Cap on candidates GET /agentic/discovery returns (and on what the
    # agentic-discovery skill is expected to write per scan) — keeps the Discovery
    # section of the Agentic Trading tab bounded regardless of how many symbols a
    # broker scan matches. Read live here (never re-typed as a literal in the reader
    # or the webapp) per this repo's "thresholds come from settings" convention.
    AGENTIC_MAX_CANDIDATES: int = Field(
        default=25,
        description=(
            "Max candidates GET /agentic/discovery returns from "
            "output/scan_candidates.json."
        ),
    )
    # --- Discovery auto-watch (pilots/discovery_watchlist_sync.py) ---
    DISCOVERY_AUTO_WATCH_ENABLED: bool = Field(
        default=True,
        description=(
            "Each daemon cycle, add every candidate of a new scan_candidates.json "
            "to watchlist.txt, and remove names it added that read SELL for "
            "DISCOVERY_AUTO_WATCH_SELL_DAYS trading days or that the active-name "
            "limit rotates out. Off: the file is never changed by this feature."
        ),
    )
    DISCOVERY_AUTO_WATCH_MAX_ACTIVE: int = Field(
        default=250,
        ge=1,
        description=(
            "Most active (not rating-auto-dropped) watchlist names the discovery "
            "auto-watch lets the file reach. At it, a new candidate only replaces "
            "an added name rated the same or worse (SELL, unscored, HOLD, BUY), "
            "oldest first. Starts at 250; raise it toward 400 once cycle timings "
            "(DATA_FETCH_TASK_TIMEOUT_SECONDS) are measured to hold."
        ),
    )
    DISCOVERY_AUTO_WATCH_SELL_DAYS: int = Field(
        default=5,
        ge=1,
        description=(
            "Consecutive NYSE trading days a name added by the discovery "
            "auto-watch must read SELL before it is removed from watchlist.txt."
        ),
    )
    # --- Multifactor signal (signals/multifactor.py) ---
    MULTIFACTOR_MICROCAP_THRESHOLD: float = Field(
        default=300_000_000.0,
        description=(
            "Tickers with Market Cap below this (USD) are excluded from the "
            "cross-sectional z-scoring population in signals/multifactor.py "
            "and receive a neutral (0.0) score rather than fabricated factor "
            "exposure."
        ),
    )

    # --- Meta-labeling (ml/meta_labeling.py) ---
    # Hard gate: if any primary signal's MetaLabeler returns P(correct) below
    # this threshold, SignalAggregator sets meta_label_composite = 0.0, which
    # zeroes the Kelly Target for that cycle. Only applies when a MetaLabeler
    # is registered for that signal in global_meta_registry; default is 1.0
    # (no-op) when no MetaLabeler is registered.
    META_LABEL_MIN_CONFIDENCE: float = Field(
        default=0.4,
        description=(
            "Minimum meta-label probability for a primary signal to contribute "
            "to sizing. If predict_proba < META_LABEL_MIN_CONFIDENCE, the "
            "meta_label_composite is forced to 0.0 (position zeroed for the cycle)."
        ),
    )
    # Master switch for the runtime registration of trained meta-labelers
    # (ml/meta_bootstrap.bootstrap_meta_registry). When True (default), both
    # entry points attempt to load any saved meta-labeler pickle at startup and
    # register it into global_meta_registry so the aggregator's meta_hard_gate
    # can fire. When no saved model exists this is a strict no-op (behavior
    # identical to the pre-meta-label platform). Set to False to disable all
    # meta-label registration regardless of saved models.
    META_LABELING_ENABLED: bool = Field(
        default=True,
        description=(
            "Enable startup registration of trained meta-labelers into "
            "global_meta_registry (ml/meta_bootstrap.py). No-op when no saved "
            "model exists; set False to disable meta-labeling entirely."
        ),
    )
    # --- Model champion/challenger check (ml/model_promotion.py) ---
    # A retrain (scripts/train_lgbm.py, scripts/train_meta_labelers.py, and the
    # monthly scripts/retrain_models.py) replaces the live model only when the
    # new one is not clearly worse than the model the registry row describes.
    ML_CHAMPION_CHALLENGER_ENABLED: bool = Field(
        default=True,
        description=(
            "Before a retrained LGBM ranker or meta-labeler replaces the live model, "
            "compare its CPCV DSR/PBO with the current registry row's. A model that "
            "loses is saved under ml_models/challengers/ and the row is left as it "
            "is; every decision is logged to ml_models/promotion_log.jsonl. False "
            "restores the old behavior (every retrain goes live)."
        ),
    )
    ML_PROMOTION_DSR_TOLERANCE: float = Field(
        default=0.05,
        ge=0.0,
        description=(
            "Champion/challenger check: when both models are on the same side of "
            "the deployability gate, the current model stays if the new one's CPCV "
            "DSR is lower by more than this."
        ),
    )
    ML_PROMOTION_PBO_TOLERANCE: float = Field(
        default=0.10,
        ge=0.0,
        description=(
            "Champion/challenger check: when both models are on the same side of "
            "the deployability gate, the current model stays if the new one's PBO "
            "is higher by more than this."
        ),
    )
    META_LABELING_BACKFILL_BRIDGE_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the Forecast Backfill screen's live meta-labeler bridge. "
            "When True, ml/meta_bootstrap.py's second loop attempts to register screen-trained "
            "models (meta_labeler_backfill_<signal_id>) if they clear the PBO/DSR deployability "
            "gate and the feature-compatibility check. False (default) disables the bridge entirely."
        ),
    )
    META_LABELING_BACKFILL_ELIGIBLE_SIGNALS: list[str] = Field(
        default=[],
        description=(
            "Explicit per-signal opt-in for the Forecast Backfill meta-labeler bridge. "
            "Nothing registers even with the master flag on until a signal ID is listed here."
        ),
    )
    META_LABELING_BACKFILL_DEFAULT_HORIZON_DAYS: int = Field(
        default=10,
        description="Default trading horizon (days) for the live backfill bridge when no per-signal override exists.",
    )
    META_LABELING_BACKFILL_LIVE_HORIZON_DAYS: dict[str, int] = Field(
        default={},
        description="Per-signal override for the live backfill bridge horizon (e.g. {'timeseries_momentum': 20}).",
    )

    # --- Snapshot rotation & Δ-band diff (scripts/snapshot_diff.py) ---
    # Each orchestrator/advisory run writes output/state_snapshot.json AND
    # a rotated copy under output/history/state_snapshot_<UTC>.json. The
    # daily HTML report reads the two most-recent rotated snapshots and
    # renders a "Δ Since Last Run" band at the top of the report so the
    # operator sees, at a glance, which signals flipped, which holdings
    # were added/dropped, and which conviction scores moved materially.
    # Rotation pruning, the conviction-delta threshold for "material", and
    # the on-disk history directory name are operator-tunable.
    SNAPSHOT_HISTORY_DAYS: int = Field(
        default=30,
        description=(
            "Rotated state-snapshot files older than this many days are "
            "pruned from OUTPUT_DIR/history on every run. 0 disables pruning."
        ),
    )
    SNAPSHOT_CONVICTION_DELTA_THRESHOLD: float = Field(
        default=0.2,
        description=(
            "Per-symbol conviction (advisory_conviction) deltas with absolute "
            "value at or above this threshold are surfaced in the Δ Since Last "
            "Run band. Smaller moves are suppressed as noise."
        ),
    )

    # --- Symbol watch alerts (watch_engine.py, Tier 1.4) ---
    # Path to the YAML file that defines symbol-watch alert rules.  Evaluated
    # at the end of every run_once() cycle; missing file = no rules (no-op).
    # Rule types: action_change, conviction_above, conviction_below.
    # See watch_rules.yaml at the project root for the full schema.
    WATCH_RULES_FILE: str = Field(
        default="watch_rules.yaml",
        description=(
            "Path to watch_rules.yaml.  Defines per-symbol ntfy push-alert "
            "rules (action_change, conviction_above, conviction_below).  "
            "Missing file = no rules active (silent no-op)."
        ),
    )

    # --- Rationale verbosity (engine/advisory.py, Task 1.5) ---
    # Controls how much narrative detail the per-symbol advisory rationale
    # produces.  Standard mode (the default) is a single terse paragraph
    # citing the top 2-3 drivers — suitable for dashboards and notifications.
    # Verbose mode appends four labelled sections:
    #   [A] Regime context — HMM probability + FRED macro snapshot
    #   [B] Historical calibration — strategy win-rate and Kelly edge estimate
    #   [C] Signal invalidation thresholds — the conditions that void the
    #       current recommendation (RSI flip points, macro gates, sector veto)
    #   [D] Indicator theory notes — first-line __doc__ of each active
    #       signal module (pulled dynamically from signals.registry)
    # Valid values: "standard" (default) | "verbose"
    RATIONALE_VERBOSITY: str = Field(
        default="standard",
        description=(
            "Advisory rationale depth. 'standard' = top 2-3 driver paragraph "
            "(default). 'verbose' = adds regime context [A], historical "
            "calibration [B], invalidation thresholds [C], and indicator "
            "theory notes [D]. Set RATIONALE_VERBOSITY=verbose in .env."
        ),
    )

    # --- News Catalyst Signal (Tier 2.4, signals/news_catalyst.py) ---
    # Controls how far back to pull FMP company-news headlines and
    # whether to use the FinBERT neural sentiment scorer (requires
    # `pip install transformers` and either PyTorch or TensorFlow).
    # When FINBERT_ENABLED=false or transformers is unavailable, a curated
    # 80-word financial keyword lexicon is used instead — no accuracy loss
    # on very short headlines, ~10-15% worse on multi-sentence summaries.
    NEWS_LOOKBACK_DAYS: int = Field(
        default=7,
        description=(
            "Calendar days of FMP company-news headlines to score per "
            "symbol per pre_compute cycle. Longer windows add latency."
        ),
    )
    FINBERT_ENABLED: bool = Field(
        default=True,
        description=(
            "When True and `transformers` is installed, uses ProsusAI/FinBERT "
            "for headline sentiment.  When False (or transformers unavailable), "
            "falls back to the built-in keyword lexicon.  Set False to avoid "
            "the ~200 MB model download on first use."
        ),
    )
    FINBERT_BATCH_SIZE: int = Field(
        default=16,
        description=(
            "Headlines per forward pass in signals.news_catalyst.score_headlines() "
            "when a real FinBERT pipeline is loaded. Replaces the old one-headline-"
            "at-a-time scoring loop; 16-32 is a reasonable CPU batch size. Only "
            "consulted when a pipeline is active -- the lexicon fallback path "
            "scores every headline independently regardless of this value."
        ),
    )
    FINBERT_SCORE_CACHE_ENABLED: bool = Field(
        default=True,
        description=(
            "Cache FinBERT/lexicon headline scores by a SHA-256 content hash "
            "of the headline text (data/historical_store.py's "
            "finbert_score_cache table), so an unchanged headline seen again "
            "in a later cycle's lookback window is not re-scored. Pure "
            "performance optimization with identical outputs (content-hash "
            "keyed, not date-keyed -- see the finbert_score_cache DDL comment "
            "for why this carries no lookahead risk), so it defaults on. "
            "Still degrades gracefully to 'score fresh, skip the cache' when "
            "settings.HISTORICAL_STORE_ENABLED is False or the DB is "
            "otherwise unavailable (CONSTRAINT #6)."
        ),
    )

    # --- Tier 9: Claude + Gemini commentary integration (llm/) ---
    # Master switch.  When False (the default) the platform behaves byte-
    # identically to pre-Tier-9: ZERO SDK imports, ZERO network calls, the
    # deterministic template rationale and alert text remain the single SoT.
    # CONSTRAINT: API keys live in SECRET_KEYS (gui/env_io.SECRET_KEYS); the
    # toggles below live in ALLOWED_KEYS so the Strategy Matrix tab can flip
    # them without ever touching a credential.  CONSTRAINT #3.
    LLM_COMMENTARY_ENABLED: bool = Field(
        default=False,
        description=(
            "Tier 9 master switch.  When True AND the relevant provider key "
            "is set, on-demand LLM commentary is generated by the CLI and "
            "alert dispatchers.  evaluate() never calls an LLM.  Watch-alert "
            "commentary is generated off the cycle by a background thread "
            "(LLM_COMMENTARY_ALERT_BACKGROUND); rationale commentary is "
            "on-demand only (CLI + GUI button)."
        ),
    )
    LLM_COMMENTARY_RATIONALE_PROVIDER: str = Field(
        default="claude",
        description=(
            "Provider for analyst rationale generation.  'claude' (default), "
            "'gemini', or 'none' (disable rationale LLM regardless of master "
            "switch).  Either provider works for either job — this and "
            "LLM_COMMENTARY_ALERT_PROVIDER are independent, operator-chosen."
        ),
    )
    LLM_COMMENTARY_ALERT_PROVIDER: str = Field(
        default="gemini",
        description=(
            "Provider for alert commentary generation.  'gemini' (default), "
            "'claude', or 'none' (disable alert LLM regardless of master "
            "switch).  Either provider works for either job — this and "
            "LLM_COMMENTARY_RATIONALE_PROVIDER are independent, operator-chosen."
        ),
    )
    LLM_COMMENTARY_ALERT_CLAUDE_MODEL: str = Field(
        default="claude-haiku-4-5",
        description=(
            "Claude model used for watch-alert commentary only (a cheaper, "
            "faster Haiku-tier model; the rationale job keeps the provider "
            "default).  Used only when LLM_COMMENTARY_ALERT_PROVIDER=claude; "
            "Gemini ignores it.  An unavailable model only means alerts go "
            "out as the template text."
        ),
    )
    LLM_COMMENTARY_ALERT_BACKGROUND: bool = Field(
        default=True,
        description=(
            "Send watch alerts with LLM commentary from a background thread "
            "so the cycle never waits on an LLM call.  False restores the "
            "old serial in-cycle dispatch (no deploy needed)."
        ),
    )
    LLM_COMMENTARY_ALERT_MAX_CONCURRENCY: int = Field(
        default=4,
        ge=1,
        le=16,
        description="Most alert-commentary LLM calls in flight at once in the background dispatcher.",
    )
    LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS: float = Field(
        default=60.0,
        gt=0,
        description=(
            "Longest the background dispatcher waits for one batch's commentary; "
            "an alert whose text is not back by then goes out as the template alone."
        ),
    )
    WATCH_ALERT_OUTBOX_MAX_AGE_HOURS: float = Field(
        default=24.0,
        ge=0,
        description=(
            "Watch alerts queued for the background dispatcher are kept in an outbox file "
            "until pushed and replayed at the next daemon start.  An entry older than this "
            "many hours is dropped (with a WARNING) instead of sent: a day-old edge alert "
            "is misleading.  0 drops every leftover alert at start."
        ),
    )
    WATCH_ALERT_DIGEST_THRESHOLD: int = Field(
        default=5,
        ge=0,
        description=(
            "When one cycle fires MORE than this many watch alerts, they are sent as ONE digest "
            "push (grouped by transition, e.g. 'HOLD → BUY (12): ...') instead of one push each, "
            "and no LLM commentary is requested for it. Bursts of 20-60 alerts at the first "
            "regular-hours cycle were tripping ntfy's rate limit (HTTP 429, pushes lost) and making "
            "one LLM call per alert. 0 never digests (one push per alert, the old behaviour)."
        ),
    )
    LLM_COMMENTARY_CACHE_PATH: str = Field(
        default="output/llm_commentary_cache.json",
        description=(
            "JSON cache for LLM commentary results.  Day-bucketed; safe to "
            "delete manually.  Lives under output/ which is gitignored."
        ),
    )
    LLM_COMMENTARY_TIMEOUT_SECONDS: int = Field(
        default=8,
        description=(
            "Hard wall-clock timeout per provider call.  Exceeding it counts "
            "as a soft failure (returns None; caller falls back to template)."
        ),
    )
    LLM_STATUS_MAX_AGE_HOURS: float = Field(
        default=24.0,
        description=(
            "Age bound for TRANSIENT last-call verdicts (rate_limit / network / "
            "timeout / schema / unknown) recorded in output/llm_status.json by "
            "llm/status_store.py.  Past this many hours a transient verdict is "
            "reported with source='expired' and never claimed as current.  "
            "Deliberately does NOT bound 'auth' or 'ok' verdicts — those are "
            "properties of the KEY and are invalidated by a key change "
            "(fingerprint mismatch), not by the clock."
        ),
    )
    ANTHROPIC_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Anthropic API key for the Claude provider.  Required whenever "
            "either LLM_COMMENTARY_RATIONALE_PROVIDER or "
            "LLM_COMMENTARY_ALERT_PROVIDER is set to 'claude'.  Unset → that "
            "job's LLM disabled, template fallback kicks in."
        ),
    )
    GEMINI_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Google AI Studio key for the Gemini provider.  Required whenever "
            "either LLM_COMMENTARY_RATIONALE_PROVIDER or "
            "LLM_COMMENTARY_ALERT_PROVIDER is set to 'gemini' (also used for "
            "chart-pattern vision and Gemini Live chat).  Unset → that job's LLM disabled, "
            "template fallback kicks in."
        ),
    )
    AI_CHAT_TIMEOUT_SECONDS: float = Field(
        default=120.0,
        description=(
            "Client-level request timeout (seconds) for the interactive AI "
            "chat endpoints (POST /api/chat's Gemini/Anthropic/OpenAI/local "
            "branches, and /ws/chat/live's Gemini Live client). None of "
            "these previously passed an explicit timeout -- Anthropic/OpenAI "
            "inherit their SDK's 10-minute default, and google-genai's own "
            "default is confirmed (by reading _api_client.py directly) to be "
            "NO TIMEOUT AT ALL when unset, the same unbounded-blocking-call "
            "pattern as the FRED incident this mirrors. 120s is deliberately "
            "larger than LLM_COMMENTARY_TIMEOUT_SECONDS/OPAL_RESEARCH_TIMEOUT_SECONDS "
            "(short, non-streaming alert/rationale text) since this covers a "
            "streaming interactive chat response -- httpx's Timeout (which "
            "all three SDKs build on) applies its read-timeout PER CHUNK for "
            "a streaming call, not as a hard end-to-end cutoff, so this "
            "bounds 'how long we wait for the next token', not total "
            "conversation length. Both chat endpoints are interactive, "
            "user-initiated, and run on a separate FastAPI process from the "
            "orchestrator daemon -- a stall here is a resource-leak/bad-UX "
            "risk on that API process, not a silent multi-day pipeline "
            "outage. See docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md."
        ),
    )
    GEMINI_LIVE_CHAT_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for the Gemini Live bidirectional WebSocket voice/audio "
            "streaming endpoint (/ws/chat/live). Active by default when GEMINI_API_KEY is present."
        ),
    )
    GEMINI_LIVE_CHAT_MODEL: str = Field(
        default="gemini-3.1-flash-live-preview",
        description=(
            "Gemini model for real-time bidirectional WebSocket live streaming "
            "conversations over the Live API."
        ),
    )
    GEMINI_LIVE_VOICE_NAME: str = Field(
        default="Aoede",
        description=(
            "Voice preset name for Gemini Live audio output (e.g. Aoede, Puck, "
            "Charon, Fenrir, Kore)."
        ),
    )
    GEMINI_CHAT_MODEL: str = Field(
        default="gemini-2.5-flash",
        description=(
            "Default Gemini model name for the REST Server-Sent Events (SSE) "
            "text chat endpoint (POST /api/chat)."
        ),
    )
    LOCAL_LLM_BASE_URL: Optional[str] = Field(
        default=None,
        description=(
            "Base URL for OpenAI-compatible local or open-source LLM server "
            "(e.g. http://localhost:11434/v1 for Ollama, vLLM, LM Studio, OpenRouter)."
        ),
    )
    LOCAL_LLM_MODEL: str = Field(
        default="llama3.3",
        description=(
            "Default model slug for local or open-source LLM requests "
            "(e.g. llama3.3, deepseek-r1, qwen2.5, mistral)."
        ),
    )
    LOCAL_LLM_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Optional API key or bearer token for local/self-hosted LLM server or OpenRouter."
        ),
    )
    AI_CHAT_DEFAULT_PROVIDER: str = Field(
        default="gemini",
        description=(
            "Default AI chat provider routing: 'gemini', 'anthropic', 'openai', 'local', or 'auto'."
        ),
    )
    AI_CHAT_DEFAULT_MODEL: Optional[str] = Field(
        default="gemini-2.5-flash",
        description=(
            "Optional explicit override for default chat model slug across all providers."
        ),
    )

    # --- Tier 9 / Scope 4: Opal research agent (llm/research.py, OpenAI/GPT) ---
    # A separate, independent opt-in master switch from LLM_COMMENTARY_ENABLED —
    # Opal's front-of-pipeline research brief can run without per-symbol
    # commentary enabled, and vice versa. Default False: zero `openai` SDK
    # reach and zero network calls when off (CONSTRAINT #6 opt-in contract).
    OPAL_RESEARCH_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for Opal, the OpenAI/GPT front-of-pipeline research "
            "agent (Tier 9 Scope 4).  Off by default — zero `openai` import and "
            "zero network calls when False.  When True AND OPENAI_API_KEY is "
            "set, generate_research_brief() produces a grounded, qualitative "
            "ResearchBrief threaded into the Claude rationale prompt."
        ),
    )
    OPAL_RESEARCH_PROVIDER: str = Field(
        default="openai",
        description=(
            "Provider for Opal research-brief generation.  'openai' (default), "
            "'gemini', or 'none' (disable regardless of the master switch).  "
            "Requires the matching API key (OPENAI_API_KEY or GEMINI_API_KEY)."
        ),
    )
    OPAL_RESEARCH_MODEL: str = Field(
        default="gpt-4o",
        description=(
            "Model name for Opal's structured-output research brief calls, "
            "interpreted per the active OPAL_RESEARCH_PROVIDER (an OpenAI model "
            "name when 'openai', a Gemini model name when 'gemini').  Left at "
            "the OpenAI-flavored default, a 'gemini' provider choice falls back "
            "to GeminiProvider's own model default instead of using this value."
        ),
    )
    OPAL_RESEARCH_TIMEOUT_SECONDS: int = Field(
        default=15,
        description=(
            "Hard wall-clock timeout per OpenAIProvider call.  Exceeding it "
            "counts as a soft failure (returns None; caller skips Opal for "
            "this cycle)."
        ),
    )
    OPENAI_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "OpenAI API key for the Opal research agent.  Unset → Opal "
            "disabled, no research brief generated (byte-identical to today)."
        ),
    )

    # --- Tier 9 / Scope 2: Gravity AI audit runner (engine/gravity_ai_runner.py) ---
    # A separate opt-in master switch from LLM_COMMENTARY_ENABLED so an
    # operator can run on-demand AI audits (uses both Claude + Gemini) without
    # having to also enable per-symbol rationale commentary.  Default False:
    # the existing Python-only Gravity steps in `Gravity AI Review Suite.py`
    # continue to run unchanged.  When True AND both API keys are set, the CLI
    # `python -m engine.gravity_ai_runner [STEP]` calls Claude as the primary
    # auditor and Gemini as the cross-checker; both responses are validated
    # against `llm.schemas.GravityAuditStepResult` and disagreement on
    # status is surfaced explicitly (the runner never picks a winner).
    GRAVITY_AI_RUNNER_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the AI Gravity audit runner (Claude auditor + "
            "Gemini cross-checker).  Off by default — the existing Python-only "
            "Gravity audit pipeline is unchanged when False.  When True, on-"
            "demand CLI runs both models against the 7 audit prompts in "
            "ai_verification_prompts.py and writes output/gravity_ai_audit.json."
        ),
    )
    GRAVITY_AI_RUNNER_OUTPUT_PATH: str = Field(
        default="output/gravity_ai_audit.json",
        description=(
            "Where the runner writes the per-step Claude + Gemini verdicts.  "
            "Lives under output/ which is gitignored."
        ),
    )
    NEWS_EARNINGS_SUPPRESS_HOURS: float = Field(
        default=48.0,
        description=(
            "Hours before next earnings date within which the news catalyst "
            "score is forced to 0.0.  Pre-earnings headlines are unreliable "
            "catalysts — the outcome isn't observable yet."
        ),
    )
    NEWS_EARNINGS_DAMPEN_DAYS: float = Field(
        default=7.0,
        description=(
            "Days before next earnings within which the news catalyst score "
            "is multiplied by 0.5 (50% dampening).  Beyond this window the "
            "full score is used."
        ),
    )
    SENTIMENT_SOCIAL_BLEND_WEIGHT: float = Field(
        default=0.4,
        description=(
            "Weight in [0, 1] on the multi-source credibility-weighted social "
            "sentiment component of NewsCatalystSignal.compute()'s blended "
            "score; the news-headline component gets (1 - this weight) -- "
            "the two always sum to 1.0 by construction (fixes the reviewed "
            "plan's M6 finding: unnormalized w1=0.4/w2=0.1 weights). Applied "
            "only when multi-source social documents exist for a symbol this "
            "trading day; gracefully degrades to headline-only (weight 1.0) "
            "otherwise -- never a fabricated social score (CONSTRAINT #4)."
        ),
    )

    # --- Correlation Cluster Awareness (Tier 2.5, research_engine.py) ---
    # Controls the on-demand hierarchical clustering computed in the GUI
    # Reports tab.  These settings are read by the GUI; the orchestrator
    # does NOT run cluster analysis automatically (on-demand only).
    CORRELATION_CLUSTER_LOOKBACK_DAYS: int = Field(
        default=60,
        description=(
            "Calendar days of daily returns used to build the pairwise "
            "correlation matrix for hierarchical clustering. 60 days ≈ 3 "
            "months, enough to capture a medium-term co-movement regime."
        ),
    )
    CORRELATION_CLUSTER_THRESHOLD: float = Field(
        default=0.4,
        description=(
            "Dendrogram cut-distance for cluster assignment.  Uses the "
            "Lopez de Prado distance d=sqrt(0.5*(1-rho)).  At 0.4, stocks "
            "with |correlation| > 0.68 merge into the same cluster.  "
            "Lower = tighter (fewer, smaller clusters); higher = looser."
        ),
    )

    # --- Dual Momentum allocator overlay ---
    USE_DUAL_MOMENTUM_OVERLAY: bool = Field(
        default=False,
        description=(
            "When True, the Dual Momentum allocator pre-screens the ticker list each "
            "run. If the allocator selects the safe asset (BIL), tickers in the risky "
            "universes (SPY, VEU) have their Kelly Target set to 0.0."
        ),
    )
    DUAL_MOMENTUM_SAFE_ASSET: str = Field(
        default="BIL",
        description="Ticker used as the safe/defensive asset in the Dual Momentum overlay.",
    )
    DUAL_MOMENTUM_RISKY_ASSETS: list[str] = Field(
        default_factory=lambda: ["SPY", "VEU"],
        description="Risky ETFs compared in the Dual Momentum cross-sectional filter.",
    )

    # ── Prompt Registry (prompt_registry/ package) ───────────────────────────
    # Versioned, cryptographically-signed, remotely-updatable store for every
    # AI-facing instruction.  Default: disabled (baseline-only, zero network).
    # See docs/plans/PROMPT_REGISTRY_PLAN.md §8 for the full security model.
    #
    # CONSTRAINT #3 — the four credential fields are Optional[str] secrets:
    # they are masked by gui/env_io.read_settings() and raise SecretWriteError
    # on any GUI write attempt.  Only ENABLED / BACKEND / PINS are in
    # ALLOWED_KEYS (GUI-writable tunables).

    PROMPT_REGISTRY_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch.  False (default) → baseline-only, zero network calls. "
            "Set True to enable remote manifest fetch and cache."
        ),
    )
    PROMPT_REGISTRY_BACKEND: str = Field(
        default="http",
        description=(
            "Storage backend: 'http' (default, protected HTTPS endpoint), "
            "'local' (LocalJSONStore from a file path), or 'firestore' (lazy import)."
        ),
    )
    PROMPT_REGISTRY_URL: Optional[str] = Field(
        default=None,
        description=(
            "HTTPS URL of the protected registry manifest endpoint "
            "(e.g. a private GitHub raw URL or S3 presigned object).  "
            "SECRET — never GUI-writable, never logged."
        ),
    )
    PROMPT_REGISTRY_TOKEN: Optional[str] = Field(
        default=None,
        description=(
            "Bearer token sent as Authorization header to PROMPT_REGISTRY_URL.  "
            "Read-only credential; the publish token is separate.  "
            "SECRET — never GUI-writable, never logged."
        ),
    )
    PROMPT_REGISTRY_PUBLISH_TOKEN: Optional[str] = Field(
        default=None,
        description=(
            "Higher-privilege credential required by 'python -m prompt_registry publish'. "
            "The platform runtime never needs this.  "
            "SECRET — never GUI-writable, never logged."
        ),
    )
    PROMPT_REGISTRY_SIGNING_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Shared HMAC-SHA256 key used by signing.verify() to authenticate every "
            "fetched prompt version.  A failed verification falls through to the "
            "disk cache → committed baseline (fail-closed).  "
            "SECRET — never GUI-writable, never logged."
        ),
    )
    PROMPT_REGISTRY_PINS: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "JSON object mapping prompt IDs to pinned version strings "
            '(e.g. {"master_preprompt": "1.2.0"}).  '
            "Overrides the remote \'latest\' pointer for each pinned ID.  "
            "GUI-writable from the Prompts tab (ALLOWED_KEYS); persisted to .env "
            "via gui/env_io.write_setting."
        ),
    )
    PROMPT_REGISTRY_REFRESH_SECONDS: int = Field(
        default=0,
        description=(
            "0 (default) = fetch only at launch / on explicit sync() call "
            "(CONSTRAINT #5 — no always-on daemon).  "
            "Positive value: long-running processes may re-sync on this interval."
        ),
    )
    PROMPT_CACHE_DIR: str = Field(
        default="output/prompt_cache",
        description=(
            "Directory for the signed-version disk cache.  "
            "Each prompt ID gets a sub-directory; up to PROMPT_CACHE_KEEP_VERSIONS "
            "signed .json files are kept per ID for offline rollback."
        ),
    )
    PROMPT_CACHE_KEEP_VERSIONS: int = Field(
        default=5,
        description=(
            "Number of signed versions to retain on disk per prompt ID.  "
            "Older versions are pruned by CacheManager.write() so rollback works "
            "offline up to this depth."
        ),
    )
    PROMPT_MAX_CHARS: int = Field(
        default=50_000,
        description=(
            "Hard upper bound on prompt body size enforced by guardrails.validate_prompt(). "
            "Bodies exceeding this are rejected as a denial-of-service mitigation."
        ),
    )

    # --- Phase 2 PR3: RAG-Powered Portfolio Contextualizer -------------------
    # Retrieves the already-ingested sentiment corpus (sentiment_ingestion_audit,
    # see data/historical_store.py) via an embedded FAISS vector index
    # (data/rag_index.py) and blends it with the deterministic sector-exposure
    # summary (engine/portfolio_exposure.py) into an optional LLM-generated
    # portfolio context note (engine/portfolio_context.py). Off by default —
    # matches the FORECAST_USE_GARCH_SIGMA opt-in convention: zero embedding
    # calls, zero LLM calls, zero vector-store I/O anywhere in the pipeline
    # until explicitly enabled AND a provider key is configured.
    RAG_PORTFOLIO_CONTEXT_ENABLED: bool = Field(
        default=False,
        description=(
            "Master switch for the RAG-powered portfolio contextualizer. "
            "When False (the default), generate_portfolio_context_note() returns "
            "the deterministic sector-exposure summary only — no retrieval, no "
            "embedding calls, no LLM call. When True AND "
            "RAG_PORTFOLIO_CONTEXT_PROVIDER is not 'none', a best-effort retrieval "
            "over the indexed sentiment corpus feeds a structured LLM note "
            "(PortfolioContextNote) alongside the always-present exposure summary."
        ),
    )
    RAG_PORTFOLIO_CONTEXT_PROVIDER: str = Field(
        default="none",
        description=(
            "LLM provider used for the final portfolio-context call — 'claude', "
            "'gemini', or 'none' (disable regardless of the master switch). "
            "Requires the matching API key (ANTHROPIC_API_KEY or GEMINI_API_KEY, "
            "both classified as SECRET_KEYS — never GUI-writable)."
        ),
    )
    RAG_EMBEDDING_PROVIDER: str = Field(
        default="openai",
        description=(
            "LLM provider used for embed_texts() calls when indexing the "
            "sentiment corpus and embedding a retrieval query — 'openai' "
            "(text-embedding-3-small) or 'gemini' (text-embedding-004). "
            "Requires the matching API key (OPENAI_API_KEY or GEMINI_API_KEY)."
        ),
    )
    RAG_INDEX_MAX_DOCUMENTS: int = Field(
        default=5000,
        description=(
            "Maximum number of documents retained in the embedded FAISS index "
            "(data/rag_index.py). When indexing would exceed this cap, the "
            "oldest rows are evicted (FIFO by insertion order) so the index "
            "stays bounded on a single-operator desktop machine."
        ),
    )
    RAG_RETRIEVAL_TOP_K: int = Field(
        default=5,
        description=(
            "Number of nearest documents returned by "
            "DocumentVectorStore.search() for one portfolio-context query."
        ),
    )
    RAG_INDEX_LOOKBACK_DAYS: int = Field(
        default=90,
        description=(
            "How many trailing days of sentiment_ingestion_audit are scanned "
            "for not-yet-embedded documents each time "
            "generate_portfolio_context_note() runs (engine/portfolio_context.py's "
            "_index_pending_documents, the only production caller of "
            "DocumentVectorStore.index_new_documents()). Already-indexed rows "
            "(tracked in rag_indexed_docs) are always skipped regardless of this "
            "window, so raising it only widens how far back a first-ever index "
            "pass will look, not how much gets re-embedded on subsequent calls."
        ),
    )

    # Master switch for the Pilots API's dead-letter retry endpoint
    # (api/pilots_api.py POST /dead-letter/retry -- triggers a full orchestrator-
    # daemon cycle via shared.daemon_client.trigger_run; it used to spawn a
    # single-symbol `main.py` subprocess, but that symbol was only merged into
    # the held/discovered universe via WATCHLIST, so it was never truly
    # per-symbol). A DEDICATED flag, per this codebase's established
    # pattern (see BROKERAGE_REFRESH_ENABLED /
    # GENERAL_SETTINGS_WRITES_ENABLED / MACRO_GATE_WRITES_ENABLED above): a
    # write with a real persistence/subprocess/network cost gets its OWN
    # flag, never rides in on an unrelated one (e.g. AUTOMATION_WRITES_ENABLED,
    # which is scoped to the daemon interval and kill-switch resume). Default
    # False. GUI-writable (added to shared/env_io.py's ALLOWED_KEYS 2026-08-08 by
    # operator decision — carries no secret material, so it's not in
    # SECRET_KEYS either; also a settings_keysets.DANGEROUS_KEYS member,
    # requiring typed confirmation on write regardless of editor), and also
    # requires FOLLOW_API_TOKEN. GET /dead-letter is read-only and NOT gated
    # by this flag (require_read_token alone, matching every other GET here).
    DEAD_LETTER_RETRY_ENABLED: bool = Field(
        default=True,
        description=(
            "Enables POST /dead-letter/retry on the Pilots API (triggers a full "
            "orchestrator-daemon cycle that re-runs the whole universe, not just "
            "the one dead-lettered symbol, and rewrites dead_letter.json; the "
            "cycle's broker step also runs when ADVISORY_ONLY=false). On by "
            "default; also requires FOLLOW_API_TOKEN. GUI-writable by operator "
            "decision (2026-08-08) — the endpoint remains gated by "
            "FOLLOW_API_TOKEN regardless, so a full pipeline re-run "
            "cannot ride in on any other writes-enabled flag."
        ),
    )

    # ── Pilots PWA parity: Prompt Registry writes / Universe sync (2026-07) ──
    # Two independent, dedicated fail-closed master-switch flags for
    # api/pilots_api.py's `PUT /prompts/pin` and api/data_api.py's
    # `POST /data/sync` respectively (see .claude/skills/pilots-endpoint/
    # SKILL.md §1's "fail-closed command + dedicated master flag" tier).
    # Both default to False (today's exact behavior — neither endpoint exists
    # in a reachable form until explicitly enabled). PROMPT_REGISTRY_WRITES_ENABLED
    # is GUI-writable (added to shared/env_io.py's ALLOWED_KEYS 2026-08-08 by
    # operator decision — carries no secret material, so it's not in
    # SECRET_KEYS either; also a settings_keysets.DANGEROUS_KEYS member,
    # requiring typed confirmation on write regardless of editor), exactly
    # like STRATEGY_WRITES_ENABLED / AUTOMATION_WRITES_ENABLED above.
    # UNIVERSE_SYNC_ENABLED (below) is GUI-writable by operator decision — see
    # its own Field description.
    PROMPT_REGISTRY_WRITES_ENABLED: bool = Field(
        default=True,
        description=(
            "FAIL-CLOSED master switch for api/pilots_api.py's `PUT /prompts/pin` "
            "(pins/clears a prompt ID's PROMPT_REGISTRY_PINS entry -- changes WHICH "
            "PROMPT TEXT THE PLATFORM ACTUALLY RUNS, a real behavioral change, not "
            "merely a config tunable). A DEDICATED flag, not "
            "STRATEGY_WRITES_ENABLED/GENERAL_SETTINGS_WRITES_ENABLED/etc: pinning a "
            "prompt version is its own risk class and must not ride in on a sibling "
            "flag scoped to a different concern. `GET /prompts` and "
            "`GET /prompts/{id}` are read-only and NOT gated by this flag "
            "(require_read_token alone, matching every other GET). Sits BEHIND the "
            "fail-closed FOLLOW_API_TOKEN command-token guard, same tier as "
            "PUT /strategy/modules. Effective only on the next daemon restart -- "
            "there is no live setter for .env-sourced config in this codebase. "
            "GUI-writable by operator decision (2026-08-08)."
        ),
    )
    UNIVERSE_SYNC_ENABLED: bool = Field(
        default=True,
        description=(
            "FAIL-CLOSED master switch for api/data_api.py's `POST /data/sync` "
            "(runs data.portfolio_sync.async_sync_now() -- a live Robinhood/broker "
            "read plus a DEFAULT_TICKERS .env write). A DEDICATED flag: this is a "
            "real broker call with a real .env side effect, a materially different "
            "risk from every fail-open GET on this API. GUI-writable (added to "
            "shared/env_io.py's ALLOWED_KEYS by operator decision) -- the endpoint "
            "remains gated by the STATE_API_TOKEN command-token guard below "
            "independently of this flag. `GET /data/sync-report` "
            "remains read-only and NOT gated by this flag. Sits behind the "
            "fail-closed require_write_token guard (STATE_API_TOKEN), matching this "
            "module's existing PUT /data/universe posture. POST /data/sync never "
            "forces an interactive-MFA live login (fetch_account_snapshot is always "
            "called with force=False) -- a headless HTTP handler must never block "
            "on stdin that will never arrive."
        ),
    )

    # --- 26. Forecast Backfill & Meta-Labeling Settings (ml/forecast_backfill.py) ---
    FORECAST_BACKFILL_HORIZONS: list[int] = Field(
        default_factory=lambda: [10, 30, 60, 90],
        description=(
            "Forecast horizons in days for multi-horizon forecast backfilling "
            "and meta-labeling (e.g. 10, 30, 60, 90 days)."
        ),
    )
    FORECAST_BACKFILL_LOOKBACK_YEARS: int = Field(
        default=4,
        description=(
            "Default backfill lookback window in years, used when the caller "
            "doesn't supply an explicit start_date (e.g. the webapp's 'Run "
            "Forecast Backfill' button, which always omits it). Computed "
            "relative to end_date at run time, not a fixed calendar date -- "
            "so the window keeps rolling forward on every re-run instead of "
            "growing unbounded."
        ),
    )
    FORECAST_BACKFILL_MOMENTUM_WINDOW: int = Field(
        default=252,
        description="Lookback window in trading days for primary TSMOM & CSMOM signals (default 252 days = 1 year).",
    )
    FORECAST_BACKFILL_VOL_SHORT_WINDOW: int = Field(
        default=20,
        description="Short rolling volatility lookback window in days (default 20 days).",
    )
    FORECAST_BACKFILL_VOL_LONG_WINDOW: int = Field(
        default=50,
        description="Long rolling volatility lookback window in days (default 50 days).",
    )
    FORECAST_BACKFILL_RSI_WINDOW: int = Field(
        default=14,
        description="RSI calculation lookback window in days (default 14 days).",
    )
    FORECAST_BACKFILL_MACD_FAST: int = Field(
        default=12,
        description="MACD fast exponential moving average span (default 12). No meta-labeler trains on MACD.",
    )
    FORECAST_BACKFILL_MACD_SLOW: int = Field(
        default=26,
        description="MACD slow exponential moving average span (default 26). No meta-labeler trains on MACD.",
    )
    FORECAST_BACKFILL_VOL_RATIO_WINDOW: int = Field(
        default=20,
        description="Volume moving average ratio lookback window in days (default 20 days). No meta-labeler trains on it.",
    )
    FORECAST_BACKFILL_TRAIN_SPLIT: float = Field(
        default=0.80,
        description="Chronological train/test split fraction (default 0.80 = 80% train, 20% test).",
    )
    FORECAST_BACKFILL_N_ESTIMATORS: int = Field(
        default=100,
        description="Number of trees/estimators for forecast meta-label classifier (default 100).",
    )
    FORECAST_BACKFILL_MAX_DEPTH: int = Field(
        default=5,
        description="Maximum tree depth for forecast meta-label classifier (default 5).",
    )
    FORECAST_BACKFILL_RANDOM_STATE: int = Field(
        default=42,
        description="Random state seed for reproducibility in forecast meta-label classifier (default 42).",
    )
    FORECAST_BACKFILL_CLASSIFIER_TYPE: str = Field(
        default="random_forest",
        description="Classifier algorithm for forecast backfilling ('random_forest' or 'lightgbm').",
    )
    # Master switch for the async, job-based forecast-backfill endpoints
    # (POST /pilots/forecast_backfill/run, POST /pilots/forecast_backfill/
    # cancel/{job_id} -- see ml/forecast_backfill_job.py / api/pilots_api.py).
    # False by default: this spawns an isolated, CPU-bound subprocess
    # (ml/forecast_backfill_worker.py) that trains and OVERWRITES the
    # meta-labeler model artifacts (ml/models/meta_*.pkl) feeding the live
    # meta_label_composite score -- a materially heavier and more
    # consequential action than an ordinary config-toggle write. GUI-writable
    # (shared/env_io.py's ALLOWED_KEYS) like every other non-secret tunable, per
    # explicit operator decision, but also a settings_keysets.DANGEROUS_KEYS
    # member (SAFETY_CRITICAL_KEY_REASONS), requiring typed confirmation on
    # write regardless of editor -- the same treatment as the other
    # 2026-08-08 "moved here from HAND_SET_ONLY_KEYS" flags in that module.
    # The endpoints remain independently gated by the FOLLOW_API_TOKEN
    # command token regardless of this flag's own value.
    FORECAST_BACKFILL_ENABLED: bool = Field(
        default=False,
        description=(
            "Enables POST /pilots/forecast_backfill/run and "
            "POST /pilots/forecast_backfill/cancel/{job_id} on the Pilots "
            "API. False by default. GUI-writable like any other non-secret "
            "tunable, but requires typed confirmation on write (a "
            "settings_keysets.DANGEROUS_KEYS member) because flipping it "
            "spawns a subprocess that retrains and overwrites production "
            "ml/models/meta_*.pkl artifacts read by live inference. "
            "GET /pilots/forecast_backfill and "
            "GET /pilots/forecast_backfill/status/{job_id} remain read-only "
            "and are NOT gated by this flag."
        ),
    )
    FORECAST_BACKFILL_DEADLINE_SECONDS: int = Field(
        default=5400,
        description=(
            "Hard wall-clock deadline for one forecast-backfill run, from "
            "worker start to a terminal result. The worker process group is "
            "SIGKILLed if it hasn't produced a result by then. Generous "
            "relative to data/robinhood_login.py's RH_LOGIN_DEADLINE_SECONDS "
            "(180s, bounded by how long a human will wait for a push "
            "notification) -- this job is a CPU-bound multi-ticker, "
            "multi-horizon model training run, not a human-approval wait. "
            "Sized (90 minutes) to cover a full run over today's real "
            "operator universe (~500 tickers), not just a small test "
            "fixture -- ml/forecast_backfill.py's AgenticForecastBackfiller "
            "genuinely exceeded the prior 1800s (30 min) default at that "
            "scale because two of its stages are not yet "
            "vectorized/checkpointed. This sandbox has no live-market "
            "network access to precisely re-measure full-universe runtime, "
            "so this is a deliberately generous, documented safety margin "
            "rather than a tightly-tuned number. It remains a hard backstop "
            "even after the pipeline's own perf fixes land -- a stuck "
            "worker must still be reaped eventually."
        ),
    )
    FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED: bool = Field(
        default=True,
        description=(
            "Gates whether ml/forecast_backfill.py::step_2_calculate_technical_features() "
            "fetches real point-in-time accrual_ratio/gross_profitability (SEC EDGAR XBRL, "
            "via data/sneqr_quality_facts.py) and sector (forecasting/data/ticker_sectors.csv) "
            "for every ticker in the run's universe -- the raw inputs "
            "signals/sector_quality_rank.py's meta-labeler needs. Default True since 2026-11-21 (operator: features ship on). False restores "
            "the old behavior byte-identically: no network call, no new columns, and "
            "every existing offline (non-@pytest.mark.network) test that constructs an engine "
            "with synthetic prices/volumes and calls step_2 directly keeps working with zero "
            "network dependency. When True, one SEC EDGAR company-facts fetch is made per "
            "ticker (throttled ~10 req/s by data/edgar_fundamentals.py's existing cross-process "
            "throttle) -- for a wide universe this can add meaningful wall-clock time to a run, "
            "even though the underlying fetch "
            "itself never raises and degrades a ticker to NaN inputs on any failure "
            "(CONSTRAINT #6)."
        ),
    )
    SNEQR_LIVE_QUALITY_FACTS_ENABLED: bool = Field(
        default=True,  # ships on (operator policy 2026-11-21)
        description=(
            "On by default. When True, ProcessingEngine.calculate_fundamental_metrics() adds the "
            "two raw inputs signals/sector_quality_rank.py (SNEQR, SIGNAL_WEIGHTS weight "
            "15.0) needs -- accrual_ratio and gross_profitability -- to every ticker of the "
            "LIVE cycle universe, computed from SEC EDGAR XBRL company facts by "
            "data/sneqr_live_quality_facts.py (the same math as data/sneqr_quality_facts.py). "
            "Strictly point-in-time: only facts whose SEC 'filed' date is on or before the "
            "cycle's US/Eastern session date are read. NaN where EDGAR has no usable facts "
            "(never fabricated). Company facts are cached per ticker for 24 h under "
            "LOCAL_DATA_ROOT/edgar_companyfacts_cache (atomic writes; the shared EDGAR "
            "throttle and timeouts apply); cache misses are fetched within the "
            "PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE ceiling (own clock) and the rest "
            "stay NaN that cycle. TRADING BEHAVIOR: turning this on makes SNEQR score "
            "tickers (+/-15 points each) instead of contributing a neutral 0, so it changes "
            "advisory scores, the execution queue and paper orders. Default False keeps "
            "today's exact behavior: no EDGAR call, no new columns, SNEQR stays inert."
        ),
    )

    @field_validator("HMM_ENSEMBLE_SEEDS", "HMM_ENSEMBLE_WINDOW_DAYS")
    @classmethod
    def _validate_hmm_ensemble(cls, value: list[int], info: ValidationInfo) -> list[int]:
        """Non-empty, no duplicates, seeds >= 0, windows >= 200 calendar days."""
        vals = [int(v) for v in value]
        if not vals:
            raise ValueError(f"{info.field_name} must not be empty")
        if len(set(vals)) != len(vals):
            raise ValueError(f"{info.field_name} must not repeat a value: {vals}")
        floor = 200 if info.field_name == "HMM_ENSEMBLE_WINDOW_DAYS" else 0
        if any(v < floor for v in vals):
            raise ValueError(f"{info.field_name} values must be >= {floor}: {vals}")
        return vals

    @field_validator("OUTPUT_DIR")
    @classmethod
    def _ensure_output_dir(cls, value: Optional[Path]) -> Optional[Path]:
        """Coerce to ``Path`` and create the directory if it does not exist.

        A ``None`` value (unset) is a no-op passthrough — the model_validator
        below fills it in from ``LOCAL_DATA_ROOT`` once every field has
        resolved, since a static field_validator cannot read another field's
        value.
        """
        if value is None:
            return None
        path = Path(value)
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning(
                "Unable to create output directory %s (%s). Proceeding anyway.",
                path,
                exc,
            )
        return path

    @field_validator("KELLY_SAMPLE_START_DATE")
    @classmethod
    def _valid_kelly_sample_start_date(cls, value: object) -> str:
        """Empty (no cut) or an ISO ``YYYY-MM-DD`` date -- anything else is
        refused at load/assignment instead of silently emptying the Kelly
        sample (2026-11-23 review). Stored as the canonical ISO string."""
        from datetime import date as _date

        text = "" if value is None else str(value).strip()
        if not text:
            return ""
        try:
            return _date.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise ValueError(
                f"KELLY_SAMPLE_START_DATE must be empty or YYYY-MM-DD, got {value!r}"
            ) from exc

    @field_validator("DAEMON_SHUTDOWN_TIMEOUT_SECONDS")
    @classmethod
    def _validate_daemon_shutdown_timeout(cls, value: float) -> float:
        return validate_daemon_shutdown_timeout(value)

    @field_validator("ROBINHOOD_EXECUTION_MODE")
    @classmethod
    def _coerce_robinhood_mode(cls, value: str) -> str:
        """Fail-safe: any value outside {off, review, live} collapses to ``off``.

        A typo, stale env value, or injection can never accidentally arm
        execution — the worst case is the inert default.
        """
        v = str(value or "").strip().lower()
        return v if v in {"off", "review", "live"} else "off"

    @field_validator("DAEMON_AGENTIC_QUEUE_MODE")
    @classmethod
    def _coerce_daemon_agentic_queue_mode(cls, value: str) -> str:
        """Fail-safe: any value outside {off, shadow, primary} collapses to ``off``.

        A typo or stale value can never make the daemon start writing a queue.
        """
        v = str(value or "").strip().lower()
        return v if v in {"off", "shadow", "primary"} else "off"

    @field_validator("DYNAMIC_SIGNAL_WEIGHTS_MODE")
    @classmethod
    def _coerce_dynamic_signal_weights_mode(cls, value: str) -> str:
        """Fail-safe: any value outside {off, shadow, on} collapses to ``off``.

        A typo can never make the dynamic multipliers start moving scores.
        """
        v = str(value or "").strip().lower()
        return v if v in {"off", "shadow", "on"} else "off"

    @field_validator("ROBINHOOD_SCHEDULED_LOGIN_TIME_ET", "ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET")
    @classmethod
    def _normalize_scheduled_login_time(cls, value: str, info: ValidationInfo) -> str:
        """Normalize a valid time to zero-padded "HH:MM". An invalid value is
        kept verbatim (so the operator sees what they typed) and logged; the
        daemon hook treats it as "scheduled login disabled". Never raises --
        a bad .env value must not take down settings load."""
        parsed = parse_scheduled_login_time(value)
        if parsed is None:
            logger.warning(
                "%s=%r is not a valid HH:MM "
                "time; the daemon's scheduled Robinhood login is disabled.",
                info.field_name, value,
            )
            return str(value or "")
        return f"{parsed[0]:02d}:{parsed[1]:02d}"

    @field_validator("HMM_COVARIANCE_TYPE")
    @classmethod
    def _coerce_hmm_covariance_type(cls, value: str) -> str:
        """Coerce HMM covariance type to lower-case, falling back to 'diag' if invalid."""
        v = str(value or "").strip().lower()
        return v if v in {"diag", "full", "spherical", "tied"} else "diag"

    @field_validator("HMM_N_ITER")
    @classmethod
    def _validate_hmm_n_iter(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("HMM_N_ITER must be greater than 0")
        return value

    @field_validator("HMM_TOL")
    @classmethod
    def _validate_hmm_tol(cls, value: float) -> float:
        if value <= 0.0:
            raise ValueError("HMM_TOL must be greater than 0")
        return value

    @field_validator("HMM_N_INITS")
    @classmethod
    def _validate_hmm_n_inits(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("HMM_N_INITS must be greater than 0")
        return value

    @field_validator("HMM_CALIBRATION_TEMPERATURE")
    @classmethod
    def _validate_hmm_calibration_temperature(cls, value: float) -> float:
        if not math.isfinite(float(value)) or value < 1.0:
            raise ValueError("HMM_CALIBRATION_TEMPERATURE must be a finite number >= 1.0")
        return float(value)

    @field_validator("HMM_CALIBRATION_TRANSITION_FLOOR")
    @classmethod
    def _validate_hmm_calibration_transition_floor(cls, value: float) -> float:
        if not math.isfinite(float(value)) or not 0.0 <= value <= 0.5:
            raise ValueError("HMM_CALIBRATION_TRANSITION_FLOOR must be between 0.0 and 0.5")
        return float(value)

    @field_validator("HMM_CALIBRATION_SMOOTHING_SESSIONS")
    @classmethod
    def _validate_hmm_calibration_smoothing_sessions(cls, value: int) -> int:
        if not 1 <= int(value) <= 20:
            raise ValueError("HMM_CALIBRATION_SMOOTHING_SESSIONS must be between 1 and 20")
        return int(value)

    @field_validator("HMM_SIDEWAYS_RISK_WEIGHT")
    @classmethod
    def _validate_hmm_sideways_risk_weight(cls, value: float) -> float:
        if not math.isfinite(float(value)) or not 0.0 <= value <= 1.0:
            raise ValueError("HMM_SIDEWAYS_RISK_WEIGHT must be between 0.0 and 1.0")
        return float(value)

    @field_validator("HMM_RISK_ON_DOWNGRADE_THRESHOLD", "HMM_RISK_OFF_AGREEMENT_THRESHOLD")
    @classmethod
    def _validate_hmm_probability_thresholds(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("Probability thresholds must be between 0.0 and 1.0")
        return value

    @field_validator("KILLSWITCH_VIX_THRESHOLD_AGREED", "KILLSWITCH_SAHM_THRESHOLD_AGREED")
    @classmethod
    def _validate_killswitch_thresholds(cls, value: float) -> float:
        if value < 0.0:
            raise ValueError("Killswitch thresholds must be non-negative")
        return value


    # --- 26. Google Trends ASVI ---
    GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS: float = Field(
        default=168.0,
        description=(
            "Hours between automated Google Trends refreshes of one term "
            "(168 = about weekly, since 2026-12-01; was 24). Due terms are also "
            "spread: each hourly pass starts at most ceil(universe / this) + 1 "
            "terms, counted over the last 55 minutes (not 60, because timer "
            "wakes land a few seconds short of an hour), so two passes a few "
            "minutes under an hour apart can together start up to twice that."
        ),
    )
    GOOGLE_TRENDS_ENABLED: bool = Field(
        default=False,
        description="Master switch for the Google Trends ASVI pipeline."
    )
    GOOGLE_TRENDS_WINDOW_DAYS: int = Field(
        default=90,
        description="Number of days per overlapping fetch window for Google Trends."
    )
    GOOGLE_TRENDS_OVERLAP_DAYS: int = Field(
        default=30,
        description="Number of days of overlap between consecutive fetch windows."
    )
    GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS: float = Field(
        default=5.0,
        description="Minimum seconds between pytrends API request ISSUANCE."
    )
    GOOGLE_TRENDS_MAX_RETRIES: int = Field(
        default=3,
        description="Retries after a pytrends HTTP 429/5xx before the request is given up on."
    )
    GOOGLE_TRENDS_COOLDOWN_THRESHOLD: int = Field(
        default=3,
        description="Consecutive FAILED pytrends requests after which calls are SKIPPED outright."
    )
    GOOGLE_TRENDS_COOLDOWN_SECONDS: float = Field(
        default=300.0,
        description="How long the Google Trends cooldown stays open."
    )
    GOOGLE_TRENDS_MAX_SECONDS_PER_CYCLE: float = Field(
        default=120.0,
        description=(
            "Hard wall-clock ceiling (seconds) for "
            "pipeline/production_steps.py::_apply_google_trends_asvi()'s entire "
            "per-cycle per-symbol TrendsStore.get_stitched_series() loop. A "
            "single unreachable/slow local store read can otherwise stack "
            "across every remaining symbol with no overall ceiling -- once "
            "this budget elapses, every remaining symbol degrades to NaN "
            "(never fabricated -- CONSTRAINT #4) for the rest of the cycle "
            "instead of continuing to attempt reads. Only consulted once "
            "GOOGLE_TRENDS_ENABLED is True."
        ),
    )
    GOOGLE_TRENDS_RAW_RETENTION_BATCHES: int = Field(
        default=14,
        ge=1,
        description=(
            "Complete Google Trends download batches kept per term in "
            "raw_trends_downloads. Older batches and their raw rows are pruned "
            "after each successful download. Keeping more than one lets you "
            "compare repeated downloads of the same days (Trends values are "
            "sampled, so they differ by a few points)."
        ),
    )
    GOOGLE_TRENDS_MAX_TERMS_PER_PASS: int = Field(
        default=10,
        ge=1,
        description=(
            "Most terms the daemon downloads from Google Trends in one refresh "
            "pass. Due terms are taken stalest first; the rest are picked up "
            "on later timer wakes. Bounds how long one pass holds the timer "
            "thread and how many requests hit Google at once."
        ),
    )
    GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED: bool = Field(
        default=True,
        description=(
            "Refresh a term by downloading only its newest window (1 request) "
            "and splicing it onto the stored series, instead of the whole "
            "year (6 requests). A full download still runs every "
            "GOOGLE_TRENDS_FULL_REFRESH_DAYS. About 4x fewer requests to "
            "Google, so a large universe can refresh daily. On by "
            "default (since 2026-12-14); set False and every refresh is a "
            "full download (the behaviour before 2026-12). "
            "Display-only data: nothing that trades reads it."
        ),
    )
    GOOGLE_TRENDS_FULL_REFRESH_DAYS: int = Field(
        default=14,
        ge=1,
        description=(
            "With GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED, the longest a term "
            "goes between full downloads. Each term's own period is fixed "
            "between half of this and all of it (from a hash of the term), so "
            "the full downloads do not all come due together. The full "
            "download re-anchors the older history that incremental splices "
            "only carry forward."
        ),
    )
    GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS: int = Field(
        default=30,
        ge=7,
        description=(
            "Fewest days the newest window must share with the stored series "
            "to rescale it. With fewer, or with no search volume in the "
            "overlap, the incremental download is recorded as failed and the "
            "term gets a full download next."
        ),
    )

    @property
    def fred_key_is_leaked(self) -> bool:
        """True if the configured FRED key is the known-compromised value.

        Compared by SHA-256 digest so the leaked literal is never stored here.
        """
        return bool(self.FRED_API_KEY) and _sha256(self.FRED_API_KEY) == LEAKED_FRED_KEY_SHA256

    def ensure_fred_configured(self) -> None:
        """Raise a clear error if no FRED API key is configured.

        Call this on the live data path before constructing a real DataEngine.
        """
        if not self.FRED_API_KEY:
            raise RuntimeError(
                "FRED_API_KEY is not configured. Set it as an environment variable "
                "or in a local .env file (see .env.example). "
                f"Obtain a free key at {FRED_ROTATION_URL}"
            )

    # Missing fields flagged by the codebase auditor (scripts/auditor/
    # stockpy_codebase_auditor.py's undeclared_env_var check).
    #
    # RH_LOGIN_WORKER and KEY are deliberately NOT declared here (enforced by tests/test_measure_settings_census.py census-gate test):
    #  - RH_LOGIN_WORKER is a structural in-process marker
    #    (os.environ.get("RH_LOGIN_WORKER") == "1", string comparison, never
    #    read via settings.X) set only by data/robinhood_login_worker.py to
    #    prove a Robinhood device-approval login is running inside its
    #    required isolated subprocess. Declaring it as a normal bool Settings
    #    field would invite setting it in .env, which would defeat that
    #    isolation guard for the main process — see .env.example's comment
    #    on it and CLAUDE.md's "Robinhood login moved from TOTP MFA to
    #    device-approval push" section.
    #  - KEY was a false positive: the auditor's undeclared_env_var check is
    #    a raw regex over file text (not AST-based), and it matched the
    #    literal string `os.environ.get("key")` inside a comment in
    #    scripts/measure_settings_census.py illustrating that script's own
    #    pattern-matching, not a real env var read anywhere in the codebase.
    WATCHLIST: str = Field(
        default="",
        description="Comma-separated list of symbols to always include in the universe.",
    )
    GCLOUD_BIN: str = Field(
        default="gcloud",
        description=(
            "Path to the gcloud binary for environment integrations. NOTE: "
            "the LIVE read of this value (mcp_remote_adapter.py, a standalone "
            "stdio-proxy script) is deliberately a raw os.environ.get("
            "'GCLOUD_BIN'), never settings.settings.X -- that script is "
            "explicitly configured via claude_desktop_config.json's own "
            "'env' block, never via .env/settings.py (see its module "
            "docstring). This field's declaration here exists for GUI/docs "
            "visibility only. tests/test_measure_settings_census.py's "
            "TestFormDOsEnvironIsFullyAllowlisted is the enforcement "
            "mechanism keeping this the only other os.environ bypass of its "
            "kind, alongside NO_VENV_REEXEC above."
        ),
    )
    GRAVITY_REQUIRE_NATIVE: bool = Field(
        default=False,
        description="Require native implementation for Gravity Review Suite.",
    )
    QDRANT_COLLECTION: str = Field(
        default="investyo_news",
        description="Qdrant collection name for RAG orchestrator.",
    )
    QDRANT_URL: str = Field(
        default="http://localhost:6333",
        description="Qdrant URL for RAG orchestrator.",
    )

    WEEKLY_DIGEST_ENABLED: bool = Field(
        default=False,
        description=(
            "Enable the weekly digest generation. Only takes effect when the "
            "persistent orchestrator daemon is running -- desktop/daemon_runtime.py's "
            "OrchestratorDaemon.maybe_dispatch_weekly_digest() is the sole "
            "caller, and that class is never constructed outside the daemon "
            "process."
        )
    )
    WEEKLY_DIGEST_INTERVAL_HOURS: float = Field(
        default=168.0,
        gt=0,
        description=(
            "Hours between weekly digest generation (default 168.0 = 7 days). "
            "Throttling is durable across a daemon restart (see "
            "desktop/daemon_runtime.py's weekly-digest state file, "
            "output/weekly_digest_state.json) -- not just the in-process last-"
            "dispatch timestamp. Must be > 0: desktop/daemon_runtime.py builds "
            "the throttle window as timedelta(hours=this value), and a zero or "
            "negative value would make (now - last_dispatched_at) < interval "
            "false on essentially every check, defeating the once-per-interval "
            "throttle and re-dispatching the digest on every timer wake."
        )
    )

    @field_validator("*", mode="before")
    @classmethod
    def _env_inline_comment_is_unset(cls, value, info: ValidationInfo):
        """Treat a value that is only a ``#`` comment as unset (field default).

        python-dotenv parses ``KEY=      # description`` as the value
        ``'# description'`` (the whitespace before ``#`` is eaten by the ``=``
        rule, so its inline-comment strip never fires). Without this guard
        that comment text became the setting -- a garbage alert channel or
        API id, or a ValidationError for a numeric key that crashed
        ``Settings()`` at import. See
        docs/known_issues/watchlist_env_inline_comment_hang.md.

        A comment here is a stripped string that starts with a run of ``#``
        followed by whitespace or the end of the string. ``#`` later in a
        value (a URL fragment) is a value, and so is a token that merely
        starts with ``#`` with no whitespace after it (a secret may), so
        neither is touched. Declared after every other field validator so,
        as a ``before`` validator, it runs first. The WARNING names the key
        only, never the value (it may sit on a secret's line).
        """
        if not isinstance(value, str) or not re.match(r"#+(?:\s|$)", value.strip()):
            return value
        field_name = info.field_name or "?"
        field = cls.model_fields.get(field_name)
        if field is None or field.is_required():
            return value
        logger.warning(
            "Setting %s holds only an inline '#' comment (a `KEY=   # note` line in "
            ".env or the environment); treating it as unset and using the field "
            "default. Put the comment on its own line above the key.",
            field_name,
        )
        return field.get_default(call_default_factory=True)

    @model_validator(mode="after")
    def _derive_local_data_root_paths(self) -> "Settings":
        """Fill in OUTPUT_DIR and OUTPUT_DIR-relative cache paths from
        LOCAL_DATA_ROOT once every field has resolved.

        A Field(default=...) expression cannot read another field's resolved
        value, so OUTPUT_DIR's "defaults to <LOCAL_DATA_ROOT>/output" behavior
        has to live here rather than as a static default. An operator's
        explicit OUTPUT_DIR=/custom/path override always wins -- this only
        ever fills in a still-None value.

        The three str-typed cache-path fields below are only re-anchored
        under the resolved OUTPUT_DIR if their value still EXACTLY matches
        the documented relative-default literal (i.e. the operator never
        overrode it) -- an explicit override (any other string) is left
        untouched.
        """
        try:
            self.LOCAL_DATA_ROOT.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning(
                "Unable to create LOCAL_DATA_ROOT directory %s (%s). Proceeding anyway.",
                self.LOCAL_DATA_ROOT,
                exc,
            )

        if self.OUTPUT_DIR is None:
            resolved_output_dir = self.LOCAL_DATA_ROOT / "output"
            try:
                resolved_output_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning(
                    "Unable to create output directory %s (%s). Proceeding anyway.",
                    resolved_output_dir,
                    exc,
                )
            self.OUTPUT_DIR = resolved_output_dir

        if self.PROMPT_CACHE_DIR == "output/prompt_cache":
            self.PROMPT_CACHE_DIR = str(self.OUTPUT_DIR / "prompt_cache")
        if self.LLM_COMMENTARY_CACHE_PATH == "output/llm_commentary_cache.json":
            self.LLM_COMMENTARY_CACHE_PATH = str(self.OUTPUT_DIR / "llm_commentary_cache.json")
        if self.GRAVITY_AI_RUNNER_OUTPUT_PATH == "output/gravity_ai_audit.json":
            self.GRAVITY_AI_RUNNER_OUTPUT_PATH = str(self.OUTPUT_DIR / "gravity_ai_audit.json")

        return self

    def warn_if_fred_key_leaked(self, log: logging.Logger = logger) -> bool:
        """Emit a CRITICAL warning if the configured key is the leaked one.

        Returns True when the leaked key was detected.
        """
        if self.fred_key_is_leaked:
            log.critical(
                "FRED_API_KEY matches the previously leaked, hardcoded value and is "
                "COMPROMISED. Rotate it immediately at %s and update your .env file.",
                FRED_ROTATION_URL,
            )
            return True
        return False


# Module-level singleton imported across the platform.
settings = Settings()


# =============================================================================
# Runtime settings store (read path) — layered ON TOP of the singleton above.
# =============================================================================
# `runtime_flags.apply_overrides` lets a field value come from
# `output/runtime_flags.json` in addition to real env vars and `.env`. It is a
# NO-OP unless that file exists, which it does not on any install today (the
# writer that creates it is a separate, later change). See runtime_flags.py's
# module docstring for the JSON shape, the precedence rule
# (real shell env > store > .env > default), and why this is a post-construction
# `setattr` layer rather than a pydantic settings source.
#
# Placement: this MUST run after `settings = Settings()` — it mutates the
# already-constructed singleton, because 146+ modules do
# `from settings import settings` and bind the OBJECT, so the singleton can
# never be reconstructed or reassigned once this module finishes importing.
#
# The import is deferred to here (rather than the module header) and wrapped so
# that ANY failure — a missing/corrupt runtime_flags.py, an unanticipated bug
# inside it, a broken python-dotenv install — degrades to "no overrides
# applied" instead of breaking `import settings` for the ENTIRE application.
# Every entry point in this platform imports this module; a raise here is a
# total outage. runtime_flags.py is independently defensive per CONSTRAINT #6;
# this is the outermost belt-and-suspenders net, not a substitute for that.
#
# RUNTIME_FLAGS_REPORT is descriptive only — nothing reads it to make a
# decision. A later task surfaces it to an operator (notably
# `.skipped_env_pinned`, which explains why a store edit did not take effect).
try:
    import runtime_flags as _runtime_flags

    RUNTIME_FLAGS_REPORT = _runtime_flags.apply_overrides(settings)
except Exception:  # pragma: no cover - defensive; must never break the import
    logger.warning(
        "runtime_flags override layer failed to load; continuing with "
        "environment/.env-sourced settings only.",
        exc_info=True,
    )
    RUNTIME_FLAGS_REPORT = None
