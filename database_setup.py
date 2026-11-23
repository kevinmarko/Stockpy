"""
InvestYo Quant Platform - Database Setup & Initialization Script
================================================================
Step 6: Transitions local flat-file storage to an institutional SQLite schema.
Dynamically maps the COLUMN_SCHEMA definition from config.py to database fields.
"""

import logging
import os
import sys

from sqlalchemy.orm import sessionmaker

# Ensure the parent directory is in the path to import config
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import config
from db_config import DEFAULT_DB_FILE as DB_FILE
from db_config import (
    create_db_engine,
    get_dbapi_connection,
    session_scope,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("DatabaseSetup")


# Explicit mapping from COLUMN_SCHEMA formats to SQLite datatypes
PANDAS_TO_SQLITE_TYPES = {
    "string": "TEXT",
    "number": "REAL",
    "currency": "REAL",
    "currency_large": "REAL",
    "percent": "REAL",
}


def type_map(col_format: str, col_key: str) -> str:
    """
    Translates COLUMN_SCHEMA format strings into SQLite data types.
    """
    fmt = col_format.lower().strip()
    # Check special case for discrete integer columns
    if col_key in ["Target_Days", "Volume"]:
        return "INTEGER"
    return PANDAS_TO_SQLITE_TYPES.get(fmt, "TEXT")


def initialize_database(db_file: str = DB_FILE):
    """
    Establishes the connection to the SQLite database and initializes tables.
    """
    if "://" not in db_file:
        db_url = f"sqlite:///{os.path.abspath(db_file)}"
    else:
        db_url = db_file
    logger.info(f"Connecting to database: {db_url}")

    engine = create_db_engine(db_url)
    Session = sessionmaker(bind=engine)

    try:
        with session_scope(Session) as session:
            # Retrieve the raw DBAPI connection for raw sqlite compatibility in setup/migration
            raw_conn = session.connection().connection
            dbapi_conn = get_dbapi_connection(raw_conn)
            cursor = dbapi_conn.cursor()

            # 1. Create ExecutionLogs Table
            logger.info("Initializing 'ExecutionLogs' table...")
            create_execution_logs_sql = """
            CREATE TABLE IF NOT EXISTS ExecutionLogs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
                status TEXT NOT NULL,
                ticker_count INTEGER NOT NULL,
                execution_time_seconds REAL,
                error_message TEXT
            );
            """
            cursor.execute(create_execution_logs_sql)
            logger.info("'ExecutionLogs' table created successfully.")

            # 2. Create DailySignals Table
            #
            # docs/plans/CONFIG_SCHEMA_PLAN.md Phase C2 finding (re-verified at
            # implementation time, not just the plan's original snapshot):
            # NO PRODUCTION CODE ANYWHERE IN THIS REPO WRITES A ROW TO
            # DailySignals. This table is schema-created and schema-migrated
            # (see migrate_daily_signals_schema() below) on every run of this
            # module, but nothing ever populates it.
            #
            # Verification performed (broader than a literal grep, per the
            # plan's own instruction to search harder):
            #   - Literal grep for "DailySignals" across all production *.py
            #     (excluding tests/): only this module (schema owner),
            #     investyo_mcp_server.py (4 references, ALL read-only SELECT/
            #     PRAGMA queries -- SELECT COUNT(*), SELECT * ... ORDER BY
            #     date DESC LIMIT 1, SELECT MAX(date), SELECT symbol,
            #     composite_score, action, conviction ... -- confirmed by
            #     reading the surrounding function bodies, not just the
            #     matched lines), scripts/preflight_check.py (checks the DB
            #     *file* exists/non-empty, not this table specifically), and
            #     gui/panels/launcher.py (a UI label string, not code).
            #   - Dynamic/f-string SQL construction: grepped for
            #     "INSERT INTO" and ".to_sql(" across all production *.py --
            #     the only INSERT hits are ExecutionLogs (this module),
            #     forecast_errors (forecasting/forecast_tracker.py -- an
            #     unrelated table), and account_snapshots/account_positions
            #     (data/historical_store.py -- also unrelated tables). Zero
            #     ".to_sql(" call sites anywhere in production code.
            #   - git history: `git log -p --all -S "INSERT INTO DailySignals"
            #     -- '*.py'` across ALL branches returns zero hits -- no
            #     writer ever existed and was later removed.
            #   - investyo_mcp_server.py's read queries even reference
            #     columns ("symbol" lowercase, "date", "composite_score",
            #     "conviction") that don't match this table's actual schema
            #     (COLUMN_SCHEMA's keys are "Symbol" capitalized, there is no
            #     "date"/"composite_score"/"conviction" key at all) -- these
            #     reads would themselves error against the table this
            #     function actually creates, further evidence the table was
            #     never wired up end-to-end.
            #
            # transactions_store.py's `trades` table and
            # data/historical_store.py's price_bars/account_snapshots/
            # fundamentals_history/macro_history tables -- both of which
            # post-date this module's original "Step 6" framing (see the
            # module docstring above: "Transitions local flat-file storage to
            # an institutional SQLite schema") -- appear to have superseded
            # whatever DailySignals was originally meant to persist.
            #
            # Per the plan's explicit instruction, this docstring note is
            # NOT accompanied by deleting the schema-creation code below --
            # that is a product/scope decision for a human, not this
            # characterization pass. FOLLOW-UP DECISION NEEDED (flagged in
            # this PR's description): keep as dead-but-harmless schema,
            # wire up a real writer, or remove the table entirely.
            logger.info(
                "Generating 'DailySignals' table schema from config.COLUMN_SCHEMA..."
            )

            # Base columns
            columns_sql = [
                "id INTEGER PRIMARY KEY AUTOINCREMENT",
                "timestamp TEXT DEFAULT CURRENT_TIMESTAMP",
            ]

            # Dynamically build columns based on config.py COLUMN_SCHEMA definitions
            for col in config.COLUMN_SCHEMA:
                key = col["key"]
                col_type = type_map(col["format"], key)
                # Double-quote the column name to prevent syntax issues with spaces/symbols (e.g., "P/E", "Market Cap")
                columns_sql.append(f'"{key}" {col_type}')

            create_daily_signals_sql = f"""
            CREATE TABLE IF NOT EXISTS DailySignals (
                {",\n            ".join(columns_sql)}
            );
            """

            logger.debug(f"Executing SQL:\n{create_daily_signals_sql}")
            cursor.execute(create_daily_signals_sql)

            # F-07 FIX: Migrate schema — add any new COLUMN_SCHEMA columns missing from existing DB
            migrate_daily_signals_schema(cursor, dbapi_conn)

            # 3. Create Transactions Table for standardized trade journaling
            logger.info("Initializing 'Transactions' table...")
            create_transactions_sql = """
            CREATE TABLE IF NOT EXISTS Transactions (
                transaction_id TEXT PRIMARY KEY,
                execution_date TEXT NOT NULL,
                ticker TEXT NOT NULL,
                trade_type TEXT NOT NULL,
                quantity REAL NOT NULL,
                fill_price REAL NOT NULL,
                commission REAL DEFAULT 0.0,
                slippage REAL DEFAULT 0.0
            );
            """
            cursor.execute(create_transactions_sql)
            logger.info("'Transactions' table created successfully.")

            # Indexes for high-frequency queries
            logger.info("Initializing performance indexes...")
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_daily_signals_symbol_ts ON DailySignals ("Symbol", timestamp DESC);'
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_transactions_ticker_date ON Transactions (ticker, execution_date DESC);"
            )
            logger.info("Performance indexes created successfully.")

            # 4. Retrospective Learning Loop: Create paper_entry_snapshots table & indexes
            _ensure_paper_entry_snapshots_table(cursor)

            # 5. Retrospective Learning Loop: Migrate paper_closed_trades table additive columns
            migrate_paper_closed_trades_schema(cursor, dbapi_conn)

            # 6. Retrospective Learning Loop: Migrate paper_positions.entry_snapshot_id
            # (data/paper_account_store.py's PaperPosition ORM model has its OWN
            # internal migration for this column, reached whenever a write-mode
            # PaperAccountStore is constructed -- but this module is the
            # separate schema-from-scratch entry point, and a readonly store
            # (or any consumer touching paper_positions before a write-mode
            # store has ever run) would otherwise hit a bare
            # "no such column: paper_positions.entry_snapshot_id"
            # OperationalError. See docs/known_issues for the incident.
            migrate_paper_positions_schema(cursor, dbapi_conn)
    except Exception as e:
        # Unwrap SQLAlchemy OperationalError to raise raw sqlite3.OperationalError for tests
        if hasattr(e, "orig") and e.orig is not None:
            raise e.orig
        raise

    # live_trade_proposals is an ORM table (execution/live_trade_proposals_store.py)
    # that only a write-mode store creates; read-only API processes poll it, so
    # create it here too (idempotent create_all). Best-effort: a failure here
    # must not fail the schema setup above.
    try:
        from execution.live_trade_proposals_store import LiveTradeProposalStore

        LiveTradeProposalStore(db_url).engine.dispose()
        logger.info("'live_trade_proposals' table verified.")
    except Exception as e:  # noqa: BLE001 - CONSTRAINT #6
        logger.warning(f"Could not ensure the live_trade_proposals table: {e}")

    logger.info("Database initialization complete.")


# Alias for backward compatibility and test convenience
build_database = initialize_database


def migrate_daily_signals_schema(cursor, conn):
    """
    F-07 FIX: Inspects existing DailySignals columns and issues ALTER TABLE statements
    to add any new columns defined in config.COLUMN_SCHEMA that are missing.
    This ensures the schema stays synchronized with config.py across re-runs without
    dropping or truncating existing data.

    docs/plans/CONFIG_SCHEMA_PLAN.md Phase C3: this migration is, and remains,
    ADDITIVE ONLY -- it has never handled renamed or removed COLUMN_SCHEMA
    keys (a renamed key leaves the old column permanently orphaned; a
    removed key's column is silently orphaned forever with no warning).
    After the additive ADD COLUMN loop below, a non-destructive,
    warning-only orphan detector logs any live DailySignals column that no
    longer has a matching COLUMN_SCHEMA key. Columns are NEVER auto-dropped
    -- SQLite's ALTER TABLE DROP COLUMN has been available since 3.35, but a
    destructive schema change is a human decision, never an automatic one
    (CONSTRAINT #4/#6 posture; matches this codebase's "historical/runtime
    data is never destroyed automatically" convention).
    """
    cursor.execute("PRAGMA table_info(DailySignals);")
    existing_cols = {row[1] for row in cursor.fetchall()}  # row[1] = column name

    cols_to_add = []
    for col in config.COLUMN_SCHEMA:
        key = col["key"]
        col_type = type_map(col["format"], key)
        if key not in existing_cols:
            cols_to_add.append((key, col_type))

    added = []
    if cols_to_add:
        cursor.execute("BEGIN TRANSACTION;")
        for key, col_type in cols_to_add:
            try:
                cursor.execute(
                    f'ALTER TABLE DailySignals ADD COLUMN "{key}" {col_type};'
                )
                added.append(key)
                logger.info(
                    f"Migration: Added column '{key}' ({col_type}) to DailySignals."
                )
            except Exception as e:
                logger.warning(f"Could not add column '{key}': {e}")

        if added:
            try:
                conn.commit()
                logger.info(
                    f"Schema migration complete. Added {len(added)} new columns: {added}"
                )
            except Exception as e:
                logger.error(f"Schema migration commit FAILED: {e}", exc_info=True)
                try:
                    conn.rollback()
                except Exception as e2:
                    logger.error(f"Schema migration rollback failed: {e2}", exc_info=True)
        else:
            # Every ALTER TABLE in the loop failed -- BEGIN TRANSACTION above
            # opened a transaction that would otherwise never be closed,
            # leaving the connection unable to start a NEW transaction on its
            # next migration call ("cannot start a transaction within a
            # transaction"). Roll it back explicitly rather than silently
            # leaving it dangling.
            try:
                conn.rollback()
            except Exception as e:
                logger.error(f"Schema migration rollback failed: {e}", exc_info=True)
    else:
        logger.info("Schema migration: DailySignals is already up-to-date.")

    # docs/plans/CONFIG_SCHEMA_PLAN.md Phase C3 -- non-destructive orphan detection.
    # Re-read the table's columns post-migration (rather than reusing
    # existing_cols, which predates the ADD COLUMN loop above) and diff
    # against the CURRENT COLUMN_SCHEMA key set, excluding the two base
    # columns this module always creates itself (id/timestamp -- never part
    # of COLUMN_SCHEMA, never orphaned).
    try:
        cursor.execute("PRAGMA table_info(DailySignals);")
        current_cols = {row[1] for row in cursor.fetchall()}
        current_schema_keys = {c["key"] for c in config.COLUMN_SCHEMA}
        orphaned = sorted(current_cols - current_schema_keys - {"id", "timestamp"})
        if orphaned:
            logger.warning(
                "DailySignals has %d orphaned column(s) no longer in COLUMN_SCHEMA: %s. "
                "These are never dropped automatically (SQLite ALTER TABLE DROP COLUMN "
                "is available since 3.35 but intentionally not used here to avoid "
                "destructive migrations); review and drop manually if confirmed obsolete.",
                len(orphaned),
                orphaned,
            )
    except Exception as e:
        # Detection is observability-only -- never let it block/fail the
        # (already-successful) additive migration above (CONSTRAINT #6).
        logger.warning(f"Orphaned-column detection skipped due to error: {e}")


def _ensure_paper_entry_snapshots_table(cursor):
    """
    Retrospective Learning Loop: Initializes paper_entry_snapshots table and indexes.
    Captures forward-only decision context at trade open.
    """
    logger.info("Initializing 'paper_entry_snapshots' table...")
    create_table_sql = """
    CREATE TABLE IF NOT EXISTS paper_entry_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        trade_id TEXT,
        symbol TEXT NOT NULL,
        strategy_id TEXT,
        pilot_id TEXT,
        experiment_arm TEXT,
        entry_ts TEXT NOT NULL,
        entry_price REAL NOT NULL,
        side TEXT NOT NULL,
        qty REAL NOT NULL,
        client_order_id TEXT,
        provenance TEXT NOT NULL,
        provenance_tag TEXT,
        conviction REAL,
        macro_regime TEXT,
        signal_score REAL,
        raw_forecast REAL,
        forecast_model TEXT,
        key_indicators_json TEXT,
        decision_rationale TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    """
    cursor.execute(create_table_sql)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_paper_entry_snapshots_lookup ON paper_entry_snapshots (symbol, strategy_id, entry_ts);"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_paper_entry_snapshots_trade_id ON paper_entry_snapshots (trade_id);"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_paper_entry_snapshots_created ON paper_entry_snapshots (created_at DESC);"
    )
    logger.info("'paper_entry_snapshots' table and indexes verified.")


def migrate_paper_closed_trades_schema(cursor, conn):
    """
    Retrospective Learning Loop: Additive schema migration for paper_closed_trades.
    Inspects existing columns via PRAGMA table_info and issues ALTER TABLE statements
    for any missing columns (entry_snapshot_id, bridge_status, bridged_trade_id,
    bridge_error, bridged_at, exit_context_json). Non-destructive, idempotent.
    """
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='paper_closed_trades';")
    if not cursor.fetchone():
        logger.info("paper_closed_trades table does not exist yet; skipping ALTER TABLE migration.")
        return

    cursor.execute("PRAGMA table_info(paper_closed_trades);")
    existing_cols = {row[1] for row in cursor.fetchall()}

    new_columns = [
        ("entry_snapshot_id", "TEXT"),
        ("bridge_status", "TEXT DEFAULT 'not_attempted'"),
        ("bridged_trade_id", "INTEGER"),
        ("bridge_error", "TEXT"),
        ("bridged_at", "TEXT"),
        ("exit_context_json", "TEXT"),
    ]

    cols_to_add = [(col, col_type) for col, col_type in new_columns if col not in existing_cols]

    if cols_to_add:
        cursor.execute("BEGIN TRANSACTION;")
        added = []
        for col_name, col_type in cols_to_add:
            try:
                cursor.execute(f'ALTER TABLE paper_closed_trades ADD COLUMN {col_name} {col_type};')
                added.append(col_name)
                logger.info(f"Migration: Added column '{col_name}' ({col_type}) to paper_closed_trades.")
            except Exception as e:
                logger.warning(f"Could not add column '{col_name}' to paper_closed_trades: {e}")
        if added:
            try:
                conn.commit()
                logger.info(f"paper_closed_trades migration complete. Added columns: {added}")
            except Exception as e:
                logger.error(f"paper_closed_trades migration commit failed: {e}", exc_info=True)
                try:
                    conn.rollback()
                except Exception as e2:
                    logger.error(f"paper_closed_trades migration rollback failed: {e2}", exc_info=True)
        else:
            # Every ALTER TABLE in the loop failed -- `BEGIN TRANSACTION`
            # above opened a transaction that would otherwise never be
            # closed, leaving the connection unable to start a NEW
            # transaction on its next migration call ("cannot start a
            # transaction within a transaction"). Roll it back explicitly
            # rather than silently leaving it dangling.
            try:
                conn.rollback()
            except Exception as e:
                logger.error(f"paper_closed_trades migration rollback failed: {e}", exc_info=True)
    else:
        logger.info("Schema migration: paper_closed_trades is already up-to-date.")


def migrate_paper_positions_schema(cursor, conn):
    """
    Retrospective Learning Loop: Additive schema migration for paper_positions.

    Mirrors migrate_paper_closed_trades_schema's exact pattern -- inspects
    existing columns via PRAGMA table_info and issues ALTER TABLE statements
    for any missing columns (entry_snapshot_id). Non-destructive, idempotent.

    data/paper_account_store.py's PaperPosition ORM model already carries its
    own internal `_migrate_paper_positions_schema` migration for this exact
    column, run whenever a WRITE-mode PaperAccountStore is constructed -- but
    this module (database_setup.py) is the separate schema-from-scratch entry
    point, and a readonly store (or any other consumer reading
    paper_positions before a write-mode store has ever run in this process)
    would otherwise hit a bare "no such column: paper_positions.
    entry_snapshot_id" OperationalError.
    """
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='paper_positions';")
    if not cursor.fetchone():
        logger.info("paper_positions table does not exist yet; skipping ALTER TABLE migration.")
        return

    cursor.execute("PRAGMA table_info(paper_positions);")
    existing_cols = {row[1] for row in cursor.fetchall()}

    new_columns = [
        ("entry_snapshot_id", "TEXT"),
    ]

    cols_to_add = [(col, col_type) for col, col_type in new_columns if col not in existing_cols]

    if cols_to_add:
        cursor.execute("BEGIN TRANSACTION;")
        added = []
        for col_name, col_type in cols_to_add:
            try:
                cursor.execute(f'ALTER TABLE paper_positions ADD COLUMN {col_name} {col_type};')
                added.append(col_name)
                logger.info(f"Migration: Added column '{col_name}' ({col_type}) to paper_positions.")
            except Exception as e:
                logger.warning(f"Could not add column '{col_name}' to paper_positions: {e}")
        if added:
            try:
                conn.commit()
                logger.info(f"paper_positions migration complete. Added columns: {added}")
            except Exception as e:
                logger.error(f"paper_positions migration commit failed: {e}", exc_info=True)
                try:
                    conn.rollback()
                except Exception as e2:
                    logger.error(f"paper_positions migration rollback failed: {e2}", exc_info=True)
        else:
            # Same dangling-transaction guard as migrate_paper_closed_trades_schema above.
            try:
                conn.rollback()
            except Exception as e:
                logger.error(f"paper_positions migration rollback failed: {e}", exc_info=True)
    else:
        logger.info("Schema migration: paper_positions is already up-to-date.")


if __name__ == "__main__":
    import argparse

    # Zero real options -- this script has never taken any argv, and still
    # doesn't. The parser exists solely so `python -m cli_introspect.capture`
    # (scripts/build_command_manifest.py's introspection harness) can capture
    # a real parser via its monkeypatched parse_args() and add this command to
    # cli_introspect/command_manifest.json, instead of dead-lettering it (every
    # other manifest target already builds an argparse.ArgumentParser for
    # exactly this reason -- see cli_introspect/targets.py's module docstring).
    # `parser.parse_args()` raises immediately under that monkeypatch, so
    # initialize_database() is never reached during introspection -- a real
    # invocation (no monkeypatch) parses zero args and behaves identically to
    # before this change.
    _parser = argparse.ArgumentParser(
        description="InvestYo database schema setup -- CREATE TABLE IF NOT EXISTS "
        "against quant_platform.db, driven by config.COLUMN_SCHEMA. Idempotent; "
        "additive migrations only (never drops/alters destructively)."
    )
    _parser.parse_args()
    initialize_database()
