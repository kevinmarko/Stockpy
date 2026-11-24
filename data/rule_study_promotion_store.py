"""Audit table of the rule-study auto-adoption (``execution/rule_study_promotion.py``).

Table ``rule_study_promotions``: one row per study. A study's row is an
operator-readable decision record, not a ledger of every run:

* ``applying`` / ``applied`` / ``rolled_back`` / ``expired`` hold the
  study's ONE promotion slot: at most one such row per study (a partial
  unique index). A run takes the slot
  (:meth:`RuleStudyPromotionStore.claim_slot`, an ``applying`` intent row
  whose ``reason`` carries the run's claim token) BEFORE it writes the
  setting, so two overlapping runs can never both write, a re-run can never
  promote a study twice, and a rollback does not re-arm it. ``applying``
  becomes ``applied`` once the write landed (``finish_applied``), or goes
  back to an open status when the run wrote nothing or undid its write
  (``release``); both are conditional on the claim token. An ``applying`` row
  left by a run that died between its write and ``finish_applied`` is
  recovered by a later run, which first re-claims it under a new token
  (:meth:`RuleStudyPromotionStore.reclaim`), so two recoveries, or a recovery
  and the slow original run, can never both act on it
  (``execution/rule_study_promotion.py``). ``expired`` is a frozen ADOPT read
  that went stale before it could be applied
  (:meth:`RuleStudyPromotionStore.mark_expired`). ``applied`` /
  ``rolled_back`` / ``expired`` are TERMINAL.
* ``deferred`` / ``waiting_sleeve_read`` / ``refused`` / ``failed`` are the
  latest non-terminal decision for the study and are UPDATED IN PLACE each
  run (``attempts`` counts the runs that reached the same status,
  ``status_since`` is when the row entered it, ``alerted_at`` /
  ``alert_attempts`` record the last "still stuck" alert); when the study
  finally applies, that same row becomes the ``applied`` row.

Values are stored as JSON text (``value_before``, ``override_before``,
``value_after``): a paper setting may be an int, a float or a bool.
``override_before`` is SQL NULL when the runtime-flags store had no override
for the key, else the JSON of the stored value (``"null"`` for a stored null),
so a rollback can tell "restore this" from "delete the override".

Resolved through ``db_config.py``. ``get`` / ``open_row`` / ``list_rows``
degrade to ``None``/``[]`` on a DB error (CONSTRAINT #6). The two reads a
promotion decision rests on, :meth:`RuleStudyPromotionStore.terminal_row` and
:meth:`RuleStudyPromotionStore.applying_row`, raise
:class:`PromotionStoreReadError` on a DB error instead (a missing table is
still ``None``): "no row" and "could not read" lead to opposite decisions.
Write methods raise so the caller decides.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import Column, DateTime, Index, Integer, String, Text, desc, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

TABLE_NAME = "rule_study_promotions"

STATUS_APPLYING = "applying"
STATUS_APPLIED = "applied"
STATUS_ROLLED_BACK = "rolled_back"
STATUS_EXPIRED = "expired"
STATUS_DEFERRED = "deferred"
STATUS_WAITING_SLEEVE = "waiting_sleeve_read"
STATUS_REFUSED = "refused"
STATUS_FAILED = "failed"

TERMINAL_STATUSES = (STATUS_APPLIED, STATUS_ROLLED_BACK, STATUS_EXPIRED)
#: The statuses that hold the study's one promotion slot (the unique index).
SLOT_STATUSES = (STATUS_APPLYING, STATUS_APPLIED, STATUS_ROLLED_BACK, STATUS_EXPIRED)
OPEN_STATUSES = (STATUS_DEFERRED, STATUS_WAITING_SLEEVE, STATUS_REFUSED, STATUS_FAILED)

COLUMNS = [
    "id", "study_id", "arm", "key", "value_before", "override_before", "value_after",
    "read_path", "read_sha256", "sleeve_read_sha256", "status", "reason", "actor",
    "attempts", "status_since", "alerted_at", "alert_attempts", "created_at", "updated_at",
]
_DATETIME_COLUMNS = ("status_since", "alerted_at", "created_at", "updated_at")
#: Columns added after the first release, with their DDL type; ensure_table
#: adds any an older table lacks.
_ADDED_COLUMNS = (("status_since", "TIMESTAMP"), ("alerted_at", "TIMESTAMP"), ("alert_attempts", "INTEGER"))


SLOT_INDEX_NAME = "uq_rule_study_promotion_slot_v2"
#: Earlier releases' indexes (their WHERE left ``applying`` / ``expired``
#: out); dropped by ensure_table.
_OLD_INDEX_NAMES = ("uq_rule_study_promotion_terminal", "uq_rule_study_promotion_slot")
_SLOT_WHERE = "status IN ('applying', 'applied', 'rolled_back', 'expired')"
#: ``reason`` of an ``applying`` row: this prefix + the claiming run's token.
APPLYING_REASON_PREFIX = "applying:"


class PromotionStoreReadError(RuntimeError):
    """A decision-critical read (``terminal_row`` / ``applying_row``) failed:
    the answer is unknown, not "no row"."""


def claim_token(row: Optional[Dict[str, Any]]) -> Optional[str]:
    """The claim token of an ``applying`` row (None when it carries none)."""
    reason = (row or {}).get("reason")
    if not isinstance(reason, str) or not reason.startswith(APPLYING_REASON_PREFIX):
        return None
    return reason[len(APPLYING_REASON_PREFIX):] or None


class RuleStudyPromotion(Base):
    __tablename__ = TABLE_NAME
    __table_args__ = (
        # One applying/applied/rolled_back/expired row per study; open decisions are exempt.
        Index(
            SLOT_INDEX_NAME, "study_id", unique=True,
            sqlite_where=text(_SLOT_WHERE),
            postgresql_where=text(_SLOT_WHERE),
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    study_id = Column(String(64), nullable=False, index=True)
    arm = Column(String(8), nullable=True)
    key = Column(String(96), nullable=True)
    value_before = Column(String(64), nullable=True)  # JSON of the effective value
    override_before = Column(String(64), nullable=True)  # JSON of the store override; NULL = none
    value_after = Column(String(64), nullable=True)  # JSON of the value written
    read_path = Column(Text, nullable=True)
    read_sha256 = Column(String(64), nullable=True)
    sleeve_read_sha256 = Column(String(64), nullable=True)
    status = Column(String(32), nullable=False, index=True)
    reason = Column(Text, nullable=True)
    actor = Column(String(160), nullable=True)
    attempts = Column(Integer, nullable=False, default=1)
    status_since = Column(DateTime, nullable=True)  # naive UTC: when the row entered its status
    alerted_at = Column(DateTime, nullable=True)  # naive UTC: the last "still stuck" alert
    alert_attempts = Column(Integer, nullable=True)  # ``attempts`` at that alert
    created_at = Column(DateTime, nullable=False)  # naive UTC
    updated_at = Column(DateTime, nullable=False)  # naive UTC


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _row_dict(row: RuleStudyPromotion) -> Dict[str, Any]:
    out = {c: getattr(row, c) for c in COLUMNS}
    for c in _DATETIME_COLUMNS:
        out[c] = out[c].isoformat() if out[c] is not None else None
    return out


class RuleStudyPromotionStore:
    """Store for ``rule_study_promotions``."""

    def __init__(self, db_url: Optional[str] = None) -> None:
        db_url = db_url or resolve_database_url()
        self.engine = create_db_engine(db_url)
        self.Session = sessionmaker(bind=self.engine)
        self._table_ready = False

    # -- internals ------------------------------------------------------------
    def ensure_table(self) -> None:
        """Lazy ``CREATE TABLE IF NOT EXISTS`` plus the slot index (write
        path); raises on failure. A table created by an earlier release gains
        the columns added since and the current slot index, and loses the old
        indexes (whose WHERE left ``applying`` / ``expired`` out)."""
        if not self._table_ready:
            Base.metadata.create_all(self.engine)
            have = {c["name"] for c in inspect(self.engine).get_columns(TABLE_NAME)}
            with self.engine.begin() as conn:
                for name, ddl in _ADDED_COLUMNS:
                    if name not in have:
                        conn.execute(text(f"ALTER TABLE {TABLE_NAME} ADD COLUMN {name} {ddl}"))
                for old in _OLD_INDEX_NAMES:
                    conn.execute(text(f"DROP INDEX IF EXISTS {old}"))
            idx = next(i for i in RuleStudyPromotion.__table__.indexes if i.name == SLOT_INDEX_NAME)
            idx.create(self.engine, checkfirst=True)
            self._table_ready = True

    def _has_table(self) -> bool:
        return bool(inspect(self.engine).has_table(TABLE_NAME))

    def _latest(self, study_id: str, statuses: tuple, what: str) -> Optional[Dict[str, Any]]:
        """The study's newest row in ``statuses`` (None when none or no
        table); raises :class:`PromotionStoreReadError` on a DB error."""
        try:
            if not self._has_table():
                return None
            with session_scope(self.Session) as s:
                row = (
                    s.query(RuleStudyPromotion)
                    .filter(RuleStudyPromotion.study_id == study_id,
                            RuleStudyPromotion.status.in_(statuses))
                    .order_by(desc(RuleStudyPromotion.id)).first()
                )
                return _row_dict(row) if row is not None else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("rule_study_promotion_store: %s failed", what, exc_info=True)
            raise PromotionStoreReadError(f"{what} unreadable ({type(exc).__name__})") from exc

    # -- reads ------------------------------------------------------------------
    def get(self, promotion_id: int) -> Optional[Dict[str, Any]]:
        """One row by id; None when absent or unreadable (never raises)."""
        try:
            if not self._has_table():
                return None
            with session_scope(self.Session) as s:
                row = s.get(RuleStudyPromotion, int(promotion_id))
                return _row_dict(row) if row is not None else None
        except Exception:  # noqa: BLE001 -- degrade to "not found"
            logger.warning("rule_study_promotion_store: get failed", exc_info=True)
            return None

    def terminal_row(self, study_id: str) -> Optional[Dict[str, Any]]:
        """The study's applied / rolled_back / expired row, if any. Raises
        :class:`PromotionStoreReadError` when it cannot be read."""
        return self._latest(study_id, TERMINAL_STATUSES, "terminal_row")

    def applying_row(self, study_id: str) -> Optional[Dict[str, Any]]:
        """The study's ``applying`` intent row, if any (a run in flight, or one
        that died between its write and :meth:`finish_applied`). Raises
        :class:`PromotionStoreReadError` when it cannot be read."""
        return self._latest(study_id, (STATUS_APPLYING,), "applying_row")

    def open_row(self, study_id: str) -> Optional[Dict[str, Any]]:
        """The study's latest non-terminal decision row, if any (None when
        unreadable; never raises)."""
        try:
            return self._latest(study_id, OPEN_STATUSES, "open_row")
        except PromotionStoreReadError:
            return None

    def list_rows(self, limit: int = 100) -> List[Dict[str, Any]]:
        try:
            if not self._has_table():
                return []
            with session_scope(self.Session) as s:
                rows = (
                    s.query(RuleStudyPromotion)
                    .order_by(desc(RuleStudyPromotion.id)).limit(int(limit)).all()
                )
                return [_row_dict(r) for r in rows]
        except Exception:  # noqa: BLE001
            logger.warning("rule_study_promotion_store: list_rows failed", exc_info=True)
            return []

    # -- writes (raise) ---------------------------------------------------------
    def record_decision(
        self, *, study_id: str, status: str, reason: str, arm: Optional[str] = None,
        key: Optional[str] = None, value_before: Optional[str] = None,
        value_after: Optional[str] = None, read_path: Optional[str] = None,
        read_sha256: Optional[str] = None, sleeve_read_sha256: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Upsert the study's non-terminal decision row.

        Returns ``{"id", "attempts", "changed", "prev_status", "status_since",
        "alerted_at", "alert_attempts"}``: ``changed`` is True when there was
        no open row or its status/reason differ (the alert dedupe);
        ``prev_status`` is the open row's status before this call (None when
        there was none); ``attempts`` counts consecutive runs that reached the
        same status; ``status_since`` is when the row entered it (naive UTC
        datetime); ``alerted_at`` / ``alert_attempts`` are the last
        :meth:`mark_alerted` in this status (None / 0 when none). A status
        change resets the last four.
        """
        if status not in OPEN_STATUSES:
            raise ValueError(f"{status!r} is not an open decision status")
        self.ensure_table()
        now = _now()
        with session_scope(self.Session) as s:
            row = (
                s.query(RuleStudyPromotion)
                .filter(RuleStudyPromotion.study_id == study_id,
                        RuleStudyPromotion.status.in_(OPEN_STATUSES))
                .order_by(desc(RuleStudyPromotion.id)).first()
            )
            if row is None:
                row = RuleStudyPromotion(study_id=study_id, created_at=now, attempts=1)
                s.add(row)
                changed, prev_status, same = True, None, False
            else:
                prev_status = row.status
                same = row.status == status
                changed = not (same and row.reason == reason)
                row.attempts = ((row.attempts or 0) + 1) if same else 1
            if not same or row.status_since is None:
                row.status_since, row.alerted_at, row.alert_attempts = now, None, 0
            row.status, row.reason, row.updated_at = status, reason, now
            row.arm, row.key = arm, key
            row.value_before, row.value_after = value_before, value_after
            row.read_path, row.read_sha256 = read_path, read_sha256
            row.sleeve_read_sha256, row.actor = sleeve_read_sha256, actor
            s.flush()
            return {"id": int(row.id), "attempts": int(row.attempts), "changed": changed,
                    "prev_status": prev_status, "status_since": row.status_since,
                    "alerted_at": row.alerted_at, "alert_attempts": int(row.alert_attempts or 0)}

    def mark_alerted(self, promotion_id: int, attempts: int) -> bool:
        """Record a "still stuck" alert on an open row (its time and the
        ``attempts`` it was sent at). False when the row is not open."""
        self.ensure_table()
        with session_scope(self.Session) as s:
            n = (
                s.query(RuleStudyPromotion)
                .filter(RuleStudyPromotion.id == int(promotion_id),
                        RuleStudyPromotion.status.in_(OPEN_STATUSES))
                .update({"alerted_at": _now(), "alert_attempts": int(attempts)},
                        synchronize_session=False)
            )
            return n == 1

    def _take_open_row(self, study_id: str, fields: Dict[str, Any]) -> Optional[int]:
        """The study's open decision row (or a new row) gets ``fields`` (a
        slot status). Returns the row id, or None when the unique index
        refused it or the open row left its open status under us."""
        now = fields["updated_at"]
        try:
            with session_scope(self.Session) as s:
                row = (
                    s.query(RuleStudyPromotion)
                    .filter(RuleStudyPromotion.study_id == study_id,
                            RuleStudyPromotion.status.in_(OPEN_STATUSES))
                    .order_by(desc(RuleStudyPromotion.id)).first()
                )
                if row is None:
                    new = RuleStudyPromotion(study_id=study_id, created_at=now, attempts=1, **fields)
                    s.add(new)
                    s.flush()
                    return int(new.id)
                row_id = int(row.id)
                # Conditional on the row still being open: a concurrent run
                # that moved it first makes this a no-op (rowcount 0).
                n = (
                    s.query(RuleStudyPromotion)
                    .filter(RuleStudyPromotion.id == row_id,
                            RuleStudyPromotion.status.in_(OPEN_STATUSES))
                    .update(fields, synchronize_session=False)
                )
                return row_id if n == 1 else None
        except IntegrityError:
            return None

    def claim_slot(
        self, *, study_id: str, token: str, arm: str, key: str, value_before: Optional[str],
        override_before: Optional[str], value_after: str, read_path: Optional[str],
        read_sha256: Optional[str], sleeve_read_sha256: Optional[str], actor: str,
    ) -> Optional[int]:
        """Take the study's one promotion slot: its open decision row (or a new
        row) becomes an ``applying`` intent row carrying everything a recovery
        or a rollback needs (``override_before`` included). Returns the row id,
        or None when another run already holds or used the slot (the unique
        index refused it, or the open row left its open status under us).
        Raises on any other DB error."""
        self.ensure_table()
        now = _now()
        return self._take_open_row(study_id, dict(
            arm=arm, key=key, value_before=value_before, override_before=override_before,
            value_after=value_after, read_path=read_path, read_sha256=read_sha256,
            sleeve_read_sha256=sleeve_read_sha256, actor=actor, status=STATUS_APPLYING,
            reason=APPLYING_REASON_PREFIX + token, status_since=now, updated_at=now,
        ))

    def mark_expired(
        self, *, study_id: str, reason: str, arm: Optional[str], key: Optional[str],
        value_after: Optional[str], read_path: Optional[str], read_sha256: Optional[str],
        sleeve_read_sha256: Optional[str], actor: str,
    ) -> Optional[int]:
        """Settle the study as ``expired`` (terminal; it holds the slot, so a
        later run is a no-op): its open decision row (or a new row) becomes
        the ``expired`` row. Returns the row id, or None when another run
        already holds or used the slot. Raises on any other DB error."""
        self.ensure_table()
        now = _now()
        return self._take_open_row(study_id, dict(
            arm=arm, key=key, value_after=value_after, read_path=read_path, read_sha256=read_sha256,
            sleeve_read_sha256=sleeve_read_sha256, actor=actor, status=STATUS_EXPIRED,
            reason=reason, status_since=now, updated_at=now,
        ))

    def reclaim(self, promotion_id: int, *, old_token: str, new_token: str) -> bool:
        """Take over an ``applying`` row for a recovery: its token becomes
        ``new_token``, conditional on it still being ``old_token``. So two
        recoveries cannot both act, and the original run's own
        ``finish_applied`` / ``release`` no longer match. False when the row
        is not (or no longer) that ``applying`` row."""
        self.ensure_table()
        with session_scope(self.Session) as s:
            n = (
                s.query(RuleStudyPromotion)
                .filter(RuleStudyPromotion.id == int(promotion_id),
                        RuleStudyPromotion.status == STATUS_APPLYING,
                        RuleStudyPromotion.reason == APPLYING_REASON_PREFIX + old_token)
                .update({"reason": APPLYING_REASON_PREFIX + new_token, "updated_at": _now()},
                        synchronize_session=False)
            )
            return n == 1

    def finish_applied(self, promotion_id: int, *, token: Optional[str] = None,
                       reason: str = "applied") -> bool:
        """``applying`` -> ``applied``. With ``token``, only the run that
        claimed the row may move it. False when the row is not (or no longer)
        that ``applying`` row."""
        return self._move_applying(promotion_id, STATUS_APPLIED, reason, token)

    def release(self, promotion_id: int, status: str, reason: str, *,
                token: Optional[str] = None) -> bool:
        """``applying`` -> an open status (the run wrote nothing, or undid its
        write). Same token rule and return value as :meth:`finish_applied`."""
        if status not in OPEN_STATUSES:
            raise ValueError(f"{status!r} is not an open decision status")
        return self._move_applying(promotion_id, status, reason, token)

    def _move_applying(self, promotion_id: int, status: str, reason: str, token: Optional[str]) -> bool:
        self.ensure_table()
        with session_scope(self.Session) as s:
            q = s.query(RuleStudyPromotion).filter(
                RuleStudyPromotion.id == int(promotion_id),
                RuleStudyPromotion.status == STATUS_APPLYING)
            if token is not None:
                q = q.filter(RuleStudyPromotion.reason == APPLYING_REASON_PREFIX + token)
            now = _now()
            n = q.update({"status": status, "reason": reason, "updated_at": now, "status_since": now,
                          "alerted_at": None, "alert_attempts": 0},
                         synchronize_session=False)
            return n == 1

    def mark_rolled_back(self, promotion_id: int, reason: str) -> bool:
        """``applied`` -> ``rolled_back``; False when the row is not applied."""
        self.ensure_table()
        with session_scope(self.Session) as s:
            row = s.get(RuleStudyPromotion, int(promotion_id))
            if row is None or row.status != STATUS_APPLIED:
                return False
            now = _now()
            row.status, row.reason, row.updated_at, row.status_since = STATUS_ROLLED_BACK, reason, now, now
            return True


__all__ = [
    "RuleStudyPromotionStore", "RuleStudyPromotion", "IntegrityError", "TABLE_NAME",
    "STATUS_APPLYING", "STATUS_EXPIRED", "SLOT_STATUSES", "TERMINAL_STATUSES",
    "PromotionStoreReadError", "claim_token",
]
