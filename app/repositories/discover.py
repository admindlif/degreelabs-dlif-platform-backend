from datetime import datetime, timezone
from uuid import UUID
from sqlalchemy import asc, desc, func, select
from sqlalchemy.orm import Session, joinedload

from app.models.phase import Phase
from app.models.session import Session as DBSession, SessionCategory, SessionStatus
from app.models.week import Week


def get_phase_by_code(db: Session, program_id: UUID, code: str = "DISCOVER") -> Phase | None:
    stmt = select(Phase).where(
        Phase.program_id == program_id,
        Phase.code == code,
        Phase.is_active == True,
    )
    return db.scalars(stmt).first()


def get_weeks_for_phase(db: Session, phase_id: UUID) -> list[Week]:
    stmt = (
        select(Week)
        .where(Week.phase_id == phase_id)
        .order_by(asc(Week.sequence))
    )
    return list(db.scalars(stmt).all())


def get_sessions_for_cohort(
    db: Session, cohort_id: UUID, phase_id: UUID
) -> list[DBSession]:
    stmt = (
        select(DBSession)
        .where(
            DBSession.cohort_id == cohort_id,
            DBSession.phase_id == phase_id,
            DBSession.session_category == SessionCategory.REGULAR,
        )
        .order_by(asc(DBSession.sequence))
    )
    return list(db.scalars(stmt).all())


def get_doubt_clearing_sessions_for_cohort(
    db: Session,
    cohort_id: UUID,
) -> list[DBSession]:
    """Return unlocked, non-cancelled doubt-clearing sessions for a cohort in reverse chronological order."""
    stmt = (
        select(DBSession)
        .where(
            DBSession.cohort_id == cohort_id,
            DBSession.session_category == SessionCategory.DOUBT_CLEARING,
            DBSession.is_unlocked.is_(True),
            DBSession.status != SessionStatus.CANCELLED,
        )
        .order_by(
            desc(func.coalesce(DBSession.start_at, DBSession.created_at)),
            desc(DBSession.created_at),
        )
    )
    return list(db.scalars(stmt).all())


def get_doubt_clearing_sessions_for_parent_session(
    db: Session,
    cohort_id: UUID,
    related_session_number: int,
) -> list[DBSession]:
    """Return unlocked doubt-clearing sessions mapped to a specific regular session number in reverse chronological order."""
    stmt = (
        select(DBSession)
        .where(
            DBSession.cohort_id == cohort_id,
            DBSession.session_category == SessionCategory.DOUBT_CLEARING,
            DBSession.related_session_number == related_session_number,
            DBSession.is_unlocked.is_(True),
            DBSession.status != SessionStatus.CANCELLED,
        )
        .order_by(
            desc(func.coalesce(DBSession.start_at, DBSession.created_at)),
            desc(DBSession.created_at),
        )
    )
    return list(db.scalars(stmt).all())


def get_session_by_id_for_cohort(
    db: Session, session_id: UUID, cohort_id: UUID
) -> DBSession | None:
    stmt = (
        select(DBSession)
        .options(joinedload(DBSession.week))
        .where(
            DBSession.id == session_id,
            DBSession.cohort_id == cohort_id,
        )
    )
    return db.scalars(stmt).first()


def get_next_session_for_cohort(
    db: Session, cohort_id: UUID, phase_id: UUID
) -> DBSession | None:
    """
    Find the currently live session, or the first upcoming/scheduled session.
    """
    # 1. First check if any session is LIVE
    live_stmt = (
        select(DBSession)
        .where(
            DBSession.cohort_id == cohort_id,
            DBSession.phase_id == phase_id,
            DBSession.session_category == SessionCategory.REGULAR,
            DBSession.status == SessionStatus.LIVE,
        )
        .order_by(asc(DBSession.sequence))
    )
    live_session = db.scalars(live_stmt).first()
    if live_session:
        return live_session

    # 2. Otherwise find the next SCHEDULED session that has not ended
    now = datetime.now(timezone.utc)

    sched_stmt = (
        select(DBSession)
        .where(
            DBSession.cohort_id == cohort_id,
            DBSession.phase_id == phase_id,
            DBSession.session_category == SessionCategory.REGULAR,
            DBSession.status == SessionStatus.SCHEDULED,
            DBSession.end_at > now,
        )
        .order_by(
            asc(DBSession.start_at),
            asc(DBSession.sequence),
        )
    )
    return db.scalars(sched_stmt).first()
