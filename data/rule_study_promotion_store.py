"""Audit table of the rule-study auto-adoption (``execution/rule_study_promotion.py``).

Table ``rule_study_promotions``: one row per study. A study's row is an
operator-readable decision record, not a ledger of every run:

* ``applying`` / ``applied`` / ``rolled_back`` hold the study's ONE promotion
  slot: at most one such row per study (a partial unique index). A run takes
  the slot (:meth:`RuleStudyPromotionStore.claim_slot`, an ``applying``
  intent row) BEFORE it writes the setting, so two overlapping runs can never
  both write, a re-run can never promote a study twice, and a rollback does
  not re-arm it. ``applying`` becomes ``applied`` once the write landed
  (``finish_applied``), or goes back to an open status when the run wrote
  nothing or undid its write (``release``). An ``applying`` row left by a run
  that died between its write and ``finish_applied`` is recovered by a later
  run (``execution/rule_study_promotion.py``). ``applied`` / ``rolled_back``
  are TERMINAL.
* ``deferred`` / ``waiting_sleeve_read`` / ``refused`` / ``failed`` are the
  latest non-terminal decision for the study and are UPDATED IN PLACE each
  run (``attempts`` counts the runs that reached the same status); when the
  study finally applies, that same row becomes the ``applied`` row.

Values are stored as JSON text (``value_before``, ``override_before``,
``value_after``): a paper setting may be an int, a float or a bool.
``override_before`` is SQL NULL when the runtime-flags store had no override
for the key, else the JSON of the stored value (``"null"`` for a stored null),
so a rollback can tell "restore this" from "delete the override".

Resolved through ``db_config.py``. Read methods degrade to ``None``/``[]`` on
a DB error (CONSTRAINT #6); write methods raise so the caller decides.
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
STATUS_DEFERRED = "deferred"
STATUS_WAITING_SLEEVE = "waiting_sleeve_read"
STATUS_REFUSED = "refused"
STATUS_FAILED = "failed"

TERMINAL_STATUSES = (STATUS_APPLIED, STATUS_ROLLED_BACK)
#: The statuses that hold the study's one promotion slot (the unique index).
SLOT_STATUSES = (STATUS_APPLYING, STATUS_APPLIED, STATUS_ROLLED_BACK)
OPEN_STATUSES = (STATUS_DEFERRED, STATUS_WAITING_SLEEVE, STATUS_REFUSED, STATUS_FAILED)

COLUMNS = [
    "id", "study_id", "arm", "key", "value_before", "override_before", "value_after",
    "read_path", "read_sha256", "sleeve_read_sha256", "status", "reason", "actor",
    "attempts", "created_at", "updated_at",
]


SLOT_INDEX_NAME = "uq_rule_study_promotion_slot"
#: The first release's index (applied/rolled_back only); dropped by ensure_table.
_OLD_INDEX_NAME = "uq_rule_study_promotion_terminal"
_SLOT_WHERE = "status IN ('applying', 'applied', 'rolled_back')"
#: ``reason`` of an ``applying`` row: this prefix + the claiming run's token.
APPLYING_REASON_PREFIX = "applying:"


class RuleStudyPromotion(Base):
    __tablename__ = TABLE_NAME
    __table_args__ = (
        # One applying/applied/rolled_back row per study; open decisions are exempt.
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
    created_at = Column(DateTime, nullable=False)  # naive UTC
    updated_at = Column(DateTime, nullable=False)  # naive UTC


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _row_dict(row: RuleStudyPromotion) -> Dict[str, Any]:
    out = {c: getattr(row, c) for c in COLUMNS}
    for c in ("created_at", "updated_at"):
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
        path); raises on failure. A table created by the first release (whose
        unique index left ``applying`` out) gains the slot index and loses the
        old one."""
        if not self._table_ready:
            Base.metadata.create_all(self.engine)
            idx = next(i for i in RuleStudyPromotion.__table__.indexes if i.name == SLOT_INDEX_NAME)
            idx.create(self.engine, checkfirst=True)
            with self.engine.begin() as conn:
                conn.execute(text(f"DROP INDEX IF EXISTS {_OLD_INDEX_NAME}"))
            self._table_ready = True

    def _has_table(self) -> bool:
        return bool(inspect(self.engine).has_table(TABLE_NAME))

    # -- reads (never raise) ----------------------------------------------------
    def get(self, promotion_id: int) -> Optional[Dict[str, Any]]:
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
        """The study's applied/rolled_back row, if any."""
        try:
            if not self._has_table():
                return None
            with session_scope(self.Session) as s:
                row = (
                    s.query(RuleStudyPromotion)
                    .filter(RuleStudyPromotion.study_id == study_id,
                            RuleStudyPromotion.status.in_(TERMINAL_STATUSES))
                    .order_by(desc(RuleStudyPromotion.id)).first()
                )
                return _row_dict(row) if row is not None else None
        except Exception:  # noqa: BLE001
            logger.warning("rule_study_promotion_store: terminal_row failed", exc_info=True)
            return None

    def applying_row(self, study_id: str) -> Optional[Dict[str, Any]]:
        """The study's ``applying`` intent row, if any (a run in flight, or one
        that died between its write and :meth:`finish_applied`)."""
        try:
            if not self._has_table():
                return None
            with session_scope(self.Session) as s:
                row = (
                    s.query(RuleStudyPromotion)
                    .filter(RuleStudyPromotion.study_id == study_id,
                            RuleStudyPromotion.status == STATUS_APPLYING)
                    .order_by(desc(RuleStudyPromotion.id)).first()
                )
                return _row_dict(row) if row is not None else None
        except Exception:  # noqa: BLE001
            logger.warning("rule_study_promotion_store: applying_row failed", exc_info=True)
            return None

    def open_row(self, study_id: str) -> Optional[Dict[str, Any]]:
        """The study's latest non-terminal decision row, if any."""
        try:
            if not self._has_table():
                return None
            with session_scope(self.Session) as s:
                row = (
                    s.query(RuleStudyPromotion)
                    .filter(RuleStudyPromotion.study_id == study_id,
                            RuleStudyPromotion.status.in_(OPEN_STATUSES))
                    .order_by(desc(RuleStudyPromotion.id)).first()
                )
                return _row_dict(row) if row is not None else None
        except Exception:  # noqa: BLE001
            logger.warning("rule_study_promotion_store: open_row failed", exc_info=True)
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

        Returns ``{"id", "attempts", "changed", "prev_status"}``: ``changed``
        is True when there was no open row or its status/reason differ (the
        alert dedupe); ``prev_status`` is the open row's status before this
        call (None when there was none); ``attempts`` counts consecutive runs
        that reached the same status.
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
                changed, prev_status = True, None
            else:
                prev_status = row.status
                changed = not (row.status == status and row.reason == reason)
                row.attempts = ((row.attempts or 0) + 1) if row.status == status else 1
            row.status, row.reason, row.updated_at = status, reason, now
            row.arm, row.key = arm, key
            row.value_before, row.value_after = value_before, value_after
            row.read_path, row.read_sha256 = read_path, read_sha256
            row.sleeve_read_sha256, row.actor = sleeve_read_sha256, actor
            s.flush()
            return {"id": int(row.id), "attempts": int(row.attempts), "changed": changed,
                    "prev_status": prev_status}

    def save_applied(
        self, *, study_id: str, arm: str, key: str, value_before: Optional[str],
        override_before: Optional[str], value_after: str, read_path: str,
        read_sha256: Optional[str], sleeve_read_sha256: Optional[str], actor: str,
        reason: str = "applied",
    ) -> int:
        """Turn the study's open row into its ``applied`` row (or insert one).

        Raises ``IntegrityError`` when the study already has a terminal row.
        """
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
            row.arm, row.key = arm, key
            row.value_before, row.override_before, row.value_after = (
                value_before, override_before, value_after)
            row.read_path, row.read_sha256 = read_path, read_sha256
            row.sleeve_read_sha256, row.actor = sleeve_read_sha256, actor
            row.status, row.reason, row.updated_at = STATUS_APPLIED, reason, now
            s.flush()
            return int(row.id)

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
        fields = dict(
            arm=arm, key=key, value_before=value_before, override_before=override_before,
            value_after=value_after, read_path=read_path, read_sha256=read_sha256,
            sleeve_read_sha256=sleeve_read_sha256, actor=actor, status=STATUS_APPLYING,
            reason=APPLYING_REASON_PREFIX + token, updated_at=now,
        )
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
            n = q.update({"status": status, "reason": reason, "updated_at": _now()},
                         synchronize_session=False)
            return n == 1

    def mark_rolled_back(self, promotion_id: int, reason: str) -> bool:
        """``applied`` -> ``rolled_back``; False when the row is not applied."""
        self.ensure_table()
        with session_scope(self.Session) as s:
            row = s.get(RuleStudyPromotion, int(promotion_id))
            if row is None or row.status != STATUS_APPLIED:
                return False
            row.status, row.reason, row.updated_at = STATUS_ROLLED_BACK, reason, _now()
            return True


__all__ = [
    "RuleStudyPromotionStore", "RuleStudyPromotion", "IntegrityError", "TABLE_NAME",
    "STATUS_APPLYING", "SLOT_STATUSES",
]
