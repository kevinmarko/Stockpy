"""Dual-backend database configuration seam.

This module is the single source of truth for how the platform resolves its
database URL, constructs its SQLAlchemy engine, and manages session lifecycle.

By default the platform runs on a local SQLite file (`quant_platform.db` under
`settings.LOCAL_DATA_ROOT`, a machine-global root shared by every worktree on
this machine -- NOT the repo root) with WAL journaling for concurrency. Setting
`DATABASE_URL` (e.g. a `postgresql://...` DSN) transparently switches every
store onto Postgres with a pre-pinged connection pool. Backend-specific engine
tuning (SQLite PRAGMAs, Postgres pool sizing) lives here so callers never have
to branch on backend.

`session_scope()` is the canonical connection-lifecycle helper: commit on
success, rollback on exception, always close.

`create_db_engine()` is the WRITE path (every store: transactions_store,
historical_store). `create_readonly_db_engine()` is a SEPARATE, DATABASE-LEVEL
read-only seam — it is not a flag on the write path, so that grepping the name
enumerates the complete set of read-only consumers and a caller can never
silently fall back to a read-write default. The two enforcement mechanisms are
NOT equivalent by default, and this asymmetry is deliberate (CONSTRAINT #4 —
say it, don't gloss it): SQLite uses a `?mode=ro` URI, a hard boundary no
PRAGMA can revert; Postgres, absent `settings.MCP_DATABASE_URL_RO`, uses
`postgresql_readonly=True` (the `default_transaction_read_only` session GUC),
which is defense-in-depth but DEFEASIBLE by any session running arbitrary SQL.
Setting `MCP_DATABASE_URL_RO` to a DSN for a genuinely RESTRICTED role (see
`create_readonly_db_engine`'s docstring for the `CREATE ROLE` script) closes
that gap and makes both backends equally hard boundaries — that role creation
is operator/infra work this codebase cannot and must not perform on its own
(granting/restricting database access is outside what this platform's code is
permitted to do to your infrastructure).

CONSTRAINT #3: a Postgres URL can embed `user:pass@host`, so this module logs
the backend NAME only, never the full URL.
"""

from __future__ import annotations

import logging
import os
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, make_url

from settings import settings

logger = logging.getLogger(__name__)

# Anchored under settings.LOCAL_DATA_ROOT (a machine-global root shared by every
# worktree/checkout on this machine) rather than the repo root -- see settings.py's
# LOCAL_DATA_ROOT docstring and docs/architecture/data-layer.md for why.
DEFAULT_DB_FILE = str(settings.LOCAL_DATA_ROOT / "quant_platform.db")
DEFAULT_DATABASE_URL = f"sqlite:///{DEFAULT_DB_FILE}"


def resolve_database_url() -> str:
    """Return the configured DATABASE_URL, or the default SQLite file URL."""
    configured = getattr(settings, "DATABASE_URL", None)
    if configured and str(configured).strip():
        return str(configured).strip()
    return DEFAULT_DATABASE_URL


PAPER_LAB_DB_FILENAME = "paper_lab.db"
PAPER_SLEEVES_DB_FILENAME = "paper_sleeves.db"
PAPER_AGENT_DB_FILENAME = "paper_agent.db"
#: The FMP daily-bar store's own SQLite file (``data/eod_bar_store.py``).
EOD_BAR_STORE_DB_FILENAME = "fmp_eod_bars.db"


def same_database(url_a: str, url_b: str) -> bool:
    """Whether two SQLAlchemy URLs name the same database. SQLite files are
    compared by resolved path (so a relative and an absolute path to one file
    match); anything else by its normalized URL. An unparsable URL counts as
    the SAME (fail closed: callers use this to refuse sharing a database)."""
    try:
        a, b = make_url(str(url_a)), make_url(str(url_b))
        if a.get_backend_name() == "sqlite" and b.get_backend_name() == "sqlite":
            pa, pb = sqlite_file_path(str(url_a)), sqlite_file_path(str(url_b))
            if pa is None or pb is None:
                return str(url_a) == str(url_b)
            return os.path.realpath(pa) == os.path.realpath(pb)
        return a.render_as_string(hide_password=False) == b.render_as_string(hide_password=False)
    except Exception:  # noqa: BLE001 -- fail closed
        return True


def _ledger_candidate_url(configured: object, setting: str, filename: str, main: str, what: str,
                          ) -> tuple[str | None, str | None]:
    """The URL a separate paper ledger WOULD use before any sharing check:
    ``configured`` (the caller's ``settings.<setting>`` value) when set, else
    the sibling SQLite file ``LOCAL_DATA_ROOT/<filename>`` when the main
    database is a SQLite file, else ``(None, reason)``. ``setting`` is only the
    name used in the reason text. The caller reads the setting by its literal
    name (scripts/settings_liveness.py attributes the read to that key)."""
    if configured and str(configured).strip():
        return str(configured).strip(), None
    try:
        main_backend = make_url(main).get_backend_name()
    except Exception:  # noqa: BLE001
        return None, f"{what} unavailable: the main database URL could not be parsed"
    if main_backend != "sqlite" or sqlite_file_path(main) is None:
        return None, (
            f"{what} unavailable: the main database is not a SQLite file; set "
            f"{setting} to a separate database for it"
        )
    return f"sqlite:///{Path(settings.LOCAL_DATA_ROOT) / filename}", None


OPTIONS_SNAPSHOT_DB_FILENAME = "options_snapshots.db"


def resolve_options_snapshot_database_url(main_url: str | None = None) -> tuple[str | None, str | None]:
    """``(url, None)`` for the options recorder's own database
    (``LOCAL_DATA_ROOT/options_snapshots.db``), or ``(None, reason)``. Never
    the main database: chain snapshots and the no-cash shadow book
    (``data/options_snapshot_store.py``) stay out of every account reader.
    The reason never contains a URL."""
    main = main_url or resolve_database_url()
    url = f"sqlite:///{Path(settings.LOCAL_DATA_ROOT) / OPTIONS_SNAPSHOT_DB_FILENAME}"
    if same_database(url, main):
        return None, "options recorder unavailable: its database file is the main database"
    return url, None


def resolve_paper_lab_database_url(main_url: str | None = None) -> tuple[str | None, str | None]:
    """``(url, None)`` for the paper-lab ledger's own database, or
    ``(None, reason)`` when there is no safe one (fail closed, CONSTRAINT #6).

    1. ``settings.PAPER_LAB_DATABASE_URL`` when set;
    2. else, when the main database is a SQLite file, the sibling file
       ``LOCAL_DATA_ROOT/paper_lab.db``;
    3. else (main database is Postgres or another backend, no override): none.

    It never returns the main database: the lab ledger must not share the main
    paper account's ``paper_account`` row (``execution/paper_lab_ledger.py``).
    A collision with the paper-sleeves ledger's database
    (``execution/paper_sleeves_ledger.py``, 2026-12-01) is refused by the
    sleeves resolver, not here, so the lab keeps working when the sleeves URL
    is wrong.
    ``main_url`` defaults to :func:`resolve_database_url`. The reason strings
    never contain a URL (a DSN may embed credentials).
    """
    main = main_url or resolve_database_url()
    url, reason = _ledger_candidate_url(
        getattr(settings, "PAPER_LAB_DATABASE_URL", None),
        "PAPER_LAB_DATABASE_URL", PAPER_LAB_DB_FILENAME, main, "lab ledger")
    if url is None:
        if "not a SQLite file" in (reason or ""):
            reason = (
                "lab ledger unavailable: the main database is not a SQLite file; set "
                "PAPER_LAB_DATABASE_URL to a separate database for the lab"
            )
        return None, reason
    if same_database(url, main):
        return None, (
            "lab ledger unavailable: PAPER_LAB_DATABASE_URL names the main database; "
            "the lab must use its own"
        )
    # A collision with the paper-sleeves ledger's database is refused on the
    # SLEEVES side only (resolve_paper_sleeves_database_url): a mistyped
    # sleeves URL must not take the live lab ledger down with it.
    return url, None


def resolve_paper_sleeves_database_url(main_url: str | None = None) -> tuple[str | None, str | None]:
    """``(url, None)`` for the paper-sleeves ledger's own database
    (``execution/paper_sleeves_ledger.py``, 2026-12-01), or ``(None, reason)``
    when there is no safe one (fail closed, CONSTRAINT #6).

    1. ``settings.PAPER_SLEEVES_DATABASE_URL`` when set;
    2. else, when the main database is a SQLite file, the sibling file
       ``LOCAL_DATA_ROOT/paper_sleeves.db``;
    3. else (main database is Postgres or another backend, no override): none.

    Never the main database and never the paper-lab ledger's database (each is
    refused). The reason strings never contain a URL.
    """
    main = main_url or resolve_database_url()
    url, reason = _ledger_candidate_url(
        getattr(settings, "PAPER_SLEEVES_DATABASE_URL", None),
        "PAPER_SLEEVES_DATABASE_URL", PAPER_SLEEVES_DB_FILENAME, main, "sleeves ledger")
    if url is None:
        return None, reason
    if same_database(url, main):
        return None, (
            "sleeves ledger unavailable: PAPER_SLEEVES_DATABASE_URL names the main database; "
            "the sleeves must use their own"
        )
    lab, _ = _ledger_candidate_url(
        getattr(settings, "PAPER_LAB_DATABASE_URL", None),
        "PAPER_LAB_DATABASE_URL", PAPER_LAB_DB_FILENAME, main, "lab ledger")
    if lab is not None and same_database(url, lab):
        return None, (
            "sleeves ledger unavailable: its database is the paper-lab ledger's database; "
            "the sleeves must use their own"
        )
    return url, None


def resolve_paper_agent_database_url(main_url: str | None = None) -> tuple[str | None, str | None]:
    """``(url, None)`` for the agent-test ledger's own database
    (``execution/paper_agent_ledger.py``), or ``(None, reason)`` when there is
    no safe one (fail closed, CONSTRAINT #6).

    ``settings.PAPER_AGENT_DATABASE_URL`` when set, else
    ``LOCAL_DATA_ROOT/paper_agent.db`` beside a SQLite main database, else none.
    Never the main, paper-lab or paper-sleeves database. A collision is refused
    on this side only, so a wrong agent URL never takes another ledger down.
    The reason strings never contain a URL.
    """
    main = main_url or resolve_database_url()
    url, reason = _ledger_candidate_url(
        getattr(settings, "PAPER_AGENT_DATABASE_URL", None),
        "PAPER_AGENT_DATABASE_URL", PAPER_AGENT_DB_FILENAME, main, "agent ledger")
    if url is None:
        return None, reason
    if same_database(url, main):
        return None, (
            "agent ledger unavailable: PAPER_AGENT_DATABASE_URL names the main database; "
            "the agent test must use its own"
        )
    lab, _ = _ledger_candidate_url(
        getattr(settings, "PAPER_LAB_DATABASE_URL", None),
        "PAPER_LAB_DATABASE_URL", PAPER_LAB_DB_FILENAME, main, "lab ledger")
    sleeves, _ = _ledger_candidate_url(
        getattr(settings, "PAPER_SLEEVES_DATABASE_URL", None),
        "PAPER_SLEEVES_DATABASE_URL", PAPER_SLEEVES_DB_FILENAME, main, "sleeves ledger")
    for other, name in ((lab, "paper-lab"), (sleeves, "paper-sleeves")):
        if other is not None and same_database(url, other):
            return None, (
                f"agent ledger unavailable: its database is the {name} ledger's database; "
                "the agent test must use its own"
            )
    return url, None


def resolve_eod_bar_store_url(main_url: str | None = None) -> tuple[str | None, str | None]:
    """``(url, None)`` for the FMP daily-bar store's database
    (``data/eod_bar_store.py``), or ``(None, reason)`` when there is no safe
    one (fail closed, CONSTRAINT #6).

    Always the sibling SQLite file ``LOCAL_DATA_ROOT/fmp_eod_bars.db``, whatever
    backend the main database uses: the store holds research history, not
    trading state, and there is deliberately no URL override (plan
    ``.claude/fmp_bar_store_implementation_plan.md`` section 4.5). It is never the main
    database, the paper-lab ledger or the paper-sleeves ledger; a collision with
    any of them (only possible when one of those is configured to this very
    file) is refused. The reason strings never contain a URL.
    """
    url = f"sqlite:///{Path(settings.LOCAL_DATA_ROOT) / EOD_BAR_STORE_DB_FILENAME}"
    main = main_url or resolve_database_url()
    if same_database(url, main):
        return None, "bar store unavailable: the main database is the bar store's file"
    for setting in ("PAPER_LAB_DATABASE_URL", "PAPER_SLEEVES_DATABASE_URL",
                    "PAPER_AGENT_DATABASE_URL"):
        configured = getattr(settings, setting, None)
        if configured and str(configured).strip() and same_database(url, str(configured).strip()):
            return None, f"bar store unavailable: {setting} names the bar store's file"
    return url, None


LAB_FORECAST_SHADOW_DB_FILENAME = "lab_forecast_shadow.db"


def resolve_lab_forecast_shadow_database_url(main_url: str | None = None) -> tuple[str | None, str | None]:
    """``(url, None)`` for the F1/F2 live shadow's own database
    (``LOCAL_DATA_ROOT/lab_forecast_shadow.db``; ``validation/lab_vol_shadow.py``,
    ``forecasting/forecast_band_shadow.py``), or ``(None, reason)`` when there is
    no safe one (fail closed, CONSTRAINT #6).

    Measurement only, so always that sibling SQLite file whatever backend the
    main database uses, with no override. It is never the main, bar-store or a
    paper ledger's database. The reason strings never contain a URL.
    """
    url = f"sqlite:///{Path(settings.LOCAL_DATA_ROOT) / LAB_FORECAST_SHADOW_DB_FILENAME}"
    main = main_url or resolve_database_url()
    if same_database(url, main):
        return None, "forecast shadow unavailable: the main database is the shadow's file"
    for setting in ("PAPER_LAB_DATABASE_URL", "PAPER_SLEEVES_DATABASE_URL",
                    "PAPER_AGENT_DATABASE_URL"):
        configured = getattr(settings, setting, None)
        if configured and str(configured).strip() and same_database(url, str(configured).strip()):
            return None, f"forecast shadow unavailable: {setting} names the shadow's file"
    return url, None


def create_db_engine(db_url: str | None = None) -> Engine:
    """Construct a SQLAlchemy engine tuned for the resolved backend.

    - postgresql: pre-pinged connection pool with sizing + recycle.
    - sqlite (file): pre-ping + a connect-time PRAGMA hook (WAL, busy_timeout).
    - sqlite (:memory:): pre-ping only (no file, no PRAGMA hook).
    - any other backend: plain pre-pinged engine.
    """
    if db_url is None:
        db_url = resolve_database_url()

    url = make_url(db_url)
    backend = url.get_backend_name()

    if backend == "postgresql":
        engine = create_engine(
            db_url,
            echo=False,
            pool_pre_ping=True,
            pool_size=getattr(settings, "DB_POOL_SIZE", 5),
            max_overflow=getattr(settings, "DB_MAX_OVERFLOW", 10),
            pool_recycle=1800,
        )
    elif backend == "sqlite":
        # SQLite's default pool does not accept pool_size/max_overflow.
        # Use NullPool for file-based SQLite to prevent cached connections in the pool
        # from bypassing test mocks (e.g. patched sqlite3.connect) or holding file locks.
        from sqlalchemy.pool import NullPool
        is_memory = url.database in (None, "", ":memory:")
        poolclass = None if is_memory else NullPool
        engine = create_engine(db_url, echo=False, pool_pre_ping=True, poolclass=poolclass)
        if not is_memory:

            @event.listens_for(engine, "connect")
            def _set_sqlite_pragma(dbapi_conn, conn_record):  # noqa: ANN001
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=5000")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA cache_size=-64000")
                cur.close()
    else:
        engine = create_engine(db_url, echo=False, pool_pre_ping=True)

    # CONSTRAINT #3: never log the full URL — it can embed credentials.
    logger.info("DB backend: %s", backend)
    return engine


def sqlite_file_path(db_url: str) -> str | None:
    """The file path of a SQLite ``db_url``, or None when it is not a SQLite
    file (another backend, or ``:memory:``). The one parser for this; scripts
    that read the DB directly with ``sqlite3`` call it rather than slicing URLs."""
    url = make_url(db_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    return url.database


def sqlite_readonly_uri(db_path: str) -> str:
    """Build a ``file:…?mode=ro`` URI for ``sqlite3.connect(uri=True)``.

    The escaping is NOT cosmetic. SQLite terminates a URI path at the first
    ``?`` or ``#`` and percent-DECODES the path, so an unescaped ``?``/``#``/
    ``%`` in ``db_path`` silently DROPS ``?mode=ro`` and hands back a
    READ-WRITE connection with no error — a fail-open bug. ``quote(…, safe="/")``
    escapes those characters while leaving path separators intact, and (because
    it does not absolutize) preserves relative-vs-absolute paths so cwd-relative
    callers keep working.
    """
    return "file:" + urllib.parse.quote(db_path, safe="/") + "?mode=ro"


def create_readonly_db_engine(db_url: str | None = None) -> Engine:
    """Construct a DATABASE-LEVEL read-only engine for the resolved backend.

    Deliberately separate from ``create_db_engine`` (the write path) — grep this
    name to enumerate every read-only consumer, and note that read-only can
    never become a silently-omitted default. See the module docstring for the
    SQLite-vs-Postgres enforcement asymmetry.

    - postgresql, ``settings.MCP_DATABASE_URL_RO`` SET: connects DIRECTLY to that
      DSN (its own pool, never derived from the primary write engine) with
      ``postgresql_readonly=True`` layered on top as belt-and-suspenders. If that
      DSN authenticates as a restricted ROLE with no write grants, this is a
      genuine database-ENFORCED boundary — equivalent to SQLite's ``mode=ro`` —
      because even a client running arbitrary SQL cannot write; the ROLE itself
      lacks the privilege. Create such a role yourself (this codebase never
      grants/revokes database privileges on your behalf); a starting point::

          -- Run by a superuser/admin against your Postgres database.
          CREATE ROLE mcp_readonly WITH LOGIN PASSWORD '<choose-a-strong-password>';
          GRANT CONNECT ON DATABASE <your_db> TO mcp_readonly;
          GRANT USAGE ON SCHEMA public TO mcp_readonly;
          GRANT SELECT ON ALL TABLES IN SCHEMA public TO mcp_readonly;
          -- Cover tables created AFTER this grant (e.g. by a future migration):
          ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO mcp_readonly;

          Then set (as a secret, never GUI-writable — see gui/env_io.py SECRET_KEYS):
          MCP_DATABASE_URL_RO=postgresql://mcp_readonly:<password>@<host>/<your_db>

    - postgresql, ``MCP_DATABASE_URL_RO`` UNSET: delegates to ``create_db_engine``
      (reusing pool sizing/recycle) and layers ``postgresql_readonly=True`` alone
      — defense-in-depth only (see module docstring). The base engine is
      constructed internally and NEVER handed out — the returned ``OptionEngine``
      shares its pool, so leaking the parent would leak a read-write handle onto
      the same pool.
    - sqlite (file): ``file:…?mode=ro`` URI — enforced by the connection itself,
      not revertible by any PRAGMA. ``MCP_DATABASE_URL_RO`` is ignored here (a
      single-file SQLite db has no role system to point a second DSN at).
    - sqlite (:memory:) / any other backend: RAISES. Never fail open by returning
      an unenforceable read-write engine (contrast ``create_db_engine``'s
      permissive ``else`` branch, which is fine for a write path but would be a
      hole here).
    """
    if db_url is None:
        db_url = resolve_database_url()

    url = make_url(db_url)
    backend = url.get_backend_name()

    if backend == "postgresql":
        ro_dsn = getattr(settings, "MCP_DATABASE_URL_RO", None)
        if ro_dsn and str(ro_dsn).strip():
            engine = create_engine(
                str(ro_dsn).strip(),
                echo=False,
                pool_pre_ping=True,
                pool_size=getattr(settings, "DB_POOL_SIZE", 5),
                max_overflow=getattr(settings, "DB_MAX_OVERFLOW", 10),
                pool_recycle=1800,
            ).execution_options(postgresql_readonly=True)
        else:
            engine = create_db_engine(db_url).execution_options(postgresql_readonly=True)
    elif backend == "sqlite":
        if url.database in (None, "", ":memory:"):
            raise ValueError(
                "create_readonly_db_engine: read-only engine is not meaningful "
                "for in-memory SQLite (an empty, private db)."
            )
        from sqlalchemy.pool import NullPool

        # Build the read-only URL by editing the parsed URL object, NOT by
        # re-parsing a `sqlite:///file:…?mode=ro` string: make_url() would swallow
        # `?mode=ro` into .query, and a later .set(query=…) would then DROP it —
        # a silent fail-open. quote() escapes the path; update_query_dict keeps
        # BOTH mode=ro (into the file: URI) and uri=true (tells pysqlite to pass
        # uri=True to sqlite3.connect). Verified: connect_args carries `?mode=ro`.
        quoted = urllib.parse.quote(url.database, safe="/")
        ro_url = url.set(database=f"file:{quoted}").update_query_dict(
            {"mode": "ro", "uri": "true"}
        )
        engine = create_engine(ro_url, echo=False, pool_pre_ping=True, poolclass=NullPool)

        @event.listens_for(engine, "connect")
        def _set_sqlite_readonly_pragma(dbapi_conn, conn_record):  # noqa: ANN001
            # busy_timeout ONLY. `PRAGMA journal_mode=WAL` is itself a write that
            # raises "attempt to write a readonly database" on any db not ALREADY
            # in WAL mode — it only silently no-ops on one that is, so reusing the
            # write path's hook would pass against the live (WAL) quant_platform.db
            # and explode on every non-WAL tmp_path fixture. busy_timeout is
            # connection-scoped and verified safe under mode=ro.
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()
    else:
        raise ValueError(
            f"create_readonly_db_engine: read-only engine unsupported for "
            f"backend: {backend}"
        )

    # CONSTRAINT #3: never log the full URL — it can embed credentials.
    logger.info("DB backend (read-only): %s", backend)
    return engine


@contextmanager
def session_scope(session_factory: Any) -> Iterator[Any]:
    """Provide a transactional scope around a series of operations."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_dbapi_connection(raw_conn: Any) -> Any:
    """Retrieve the raw DBAPI connection from SQLAlchemy connection fairy/proxy
    without triggering SADeprecationWarning for accessing connection directly.
    """
    dbapi_conn = getattr(raw_conn, "driver_connection", None)
    if dbapi_conn is None:
        dbapi_conn = getattr(raw_conn, "connection", raw_conn)
    return dbapi_conn
