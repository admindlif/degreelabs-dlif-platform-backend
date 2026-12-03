from datetime import datetime, timezone
from uuid import UUID
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.session import Session as DBSession, SessionCategory, SessionStatus
from app.models.user import User
from app.repositories.discover import (
    get_doubt_clearing_sessions_for_cohort,
    get_doubt_clearing_sessions_for_parent_session,
    get_next_session_for_cohort,
    get_phase_by_code,
    get_session_by_id_for_cohort,
    get_sessions_for_cohort,
    get_weeks_for_phase,
)
from app.repositories.enrollment import get_active_enrollment_for_user
from app.schemas.discover import (
    DiscoverOverviewResponse,
    DiscoverProgress,
    DiscoverWeekResponse,
    DoubtClearingSessionSummary,
    SessionDetailResponse,
    SessionSummary,
)
from app.schemas.fellow_context import CohortSummary, PhaseSummary


def is_session_unlocked(
    session: DBSession,
) -> bool:
    """
    Master Session access switch.

    A Fellow can access Session-specific content only when
    an Admin has explicitly unlocked the Session.
    """
    return bool(session.is_unlocked)


def require_session_unlocked(
    session: DBSession,
) -> None:
    """
    Reject direct access to a locked Session.
    """
    if not is_session_unlocked(session):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "This Session is locked. "
                "It must be unlocked by an Admin."
            ),
        )

def _to_session_summary(
    session: DBSession,
) -> SessionSummary:
    unlocked = is_session_unlocked(session)

    # ---------------------------------------------------------
    # COMPLETED SESSION
    #
    # A session marked COMPLETED by an Admin always surfaces
    # with its real status, even if is_unlocked is False.
    # Masking a completed session as "locked" would cause:
    #   - The sidebar completion counter to under-count.
    #   - The week status to disagree with actual progress.
    # ---------------------------------------------------------
    if session.status == SessionStatus.COMPLETED:
        return SessionSummary(
            id=session.id,
            session_number=session.session_number,
            session_type=(
                session.session_type.value
                if hasattr(session.session_type, "value")
                else str(session.session_type)
            ),
            title=session.title,
            description=session.description,
            start_at=session.start_at,
            end_at=session.end_at,
            unlock_at=session.unlock_at,
            submission_enabled=session.submission_enabled,
            meeting_url=session.meeting_url,
            recording_url=session.recording_url,
            transcript_url=session.transcript_url,
            status="completed",
            sequence=session.sequence,
            # A completed session is implicitly accessible.
            is_unlocked=True,
            has_recording=bool(session.recording_url),
            has_transcript=bool(session.transcript_url),
        )

    # ---------------------------------------------------------
    # LOCKED SESSION
    #
    # Fellows can know the Session exists, but nothing
    # Session-specific is exposed.
    # ---------------------------------------------------------
    if not unlocked:
        return SessionSummary(
            id=session.id,
            session_number=session.session_number,
            session_type=None,
            # Do not expose the real Session title yet.
            title=f"Session {session.session_number}",
            description=None,
            start_at=None,
            end_at=None,
            unlock_at=None,
            submission_enabled=False,
            meeting_url=None,
            recording_url=None,
            transcript_url=None,
            status="locked",
            sequence=session.sequence,
            is_unlocked=False,
            has_recording=False,
            has_transcript=False,
        )

    # ---------------------------------------------------------
    # UNLOCKED SESSION (SCHEDULED or LIVE)
    # ---------------------------------------------------------
    return SessionSummary(
        id=session.id,
        session_number=session.session_number,
        session_type=(
            session.session_type.value
            if hasattr(session.session_type, "value",)
            else str(session.session_type)
        ),
        title=session.title,
        description=session.description,
        start_at=session.start_at,
        end_at=session.end_at,
        unlock_at=session.unlock_at,
        submission_enabled=(session.submission_enabled),
        meeting_url=session.meeting_url,
        recording_url=session.recording_url,
        transcript_url=session.transcript_url,
        status=(
            session.status.value
            if hasattr(session.status, "value")
            else str(session.status)
        ),
        sequence=session.sequence,
        is_unlocked=True,

        has_recording=bool(
            session.recording_url
            or getattr(session, "recording_r2_key", None)
            or getattr(session, "tldv_meeting_id", None)
        ),

        has_transcript=bool(
            session.transcript_url
        ),
    )


def get_fellow_sessions(
    db: Session,
    current_user: User,
) -> list[SessionSummary]:
    """
    Return every session assigned to the Fellow's active cohort.
    """
    enrollment = get_active_enrollment_for_user(db, current_user.id)
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active cohort enrollment found for current Fellow.",
        )

    cohort = enrollment.cohort
    phase = get_phase_by_code(db, cohort.program_id, code="DISCOVER")
    if not phase:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active DISCOVER phase not found.",
        )

    sessions = db.scalars(
            select(DBSession)
            .where(
                DBSession.cohort_id == cohort.id,
                DBSession.phase_id == phase.id,
                DBSession.session_category == SessionCategory.REGULAR,
            )
            .order_by(
                DBSession.sequence.asc(),
                DBSession.start_at.asc(),
            )
        ).all()

    return [
        _to_session_summary(session)
        for session in sessions
    ]


def _to_doubt_clearing_summary(session: DBSession) -> DoubtClearingSessionSummary:
    processing_status = getattr(session, "recording_processing_status", None)
    processing_status_val = (
        processing_status.value
        if hasattr(processing_status, "value")
        else (str(processing_status) if processing_status else None)
    )
    session_status_val = (
        session.status.value
        if hasattr(session.status, "value")
        else str(session.status)
    )
    category_val = (
        session.session_category.value
        if hasattr(session.session_category, "value")
        else str(getattr(session, "session_category", "doubt_clearing"))
    )

    has_recording = bool(
        session.recording_url
        or getattr(session, "recording_r2_key", None)
        or getattr(session, "tldv_meeting_id", None)
    )
    has_transcript = bool(
        session.transcript_url
        or getattr(session, "transcript_data", None)
        or getattr(session, "tldv_meeting_id", None)
    )

    return DoubtClearingSessionSummary(
        id=session.id,
        title=session.title,
        description=session.description,
        start_at=session.start_at,
        end_at=session.end_at,
        recording_duration_seconds=getattr(session, "recording_duration_seconds", None),
        session_number=session.session_number,
        related_session_number=getattr(session, "related_session_number", None),
        session_category=category_val,
        status=session_status_val,
        is_unlocked=bool(session.is_unlocked),
        has_recording=has_recording,
        has_transcript=has_transcript,
        recording_status=getattr(session, "recording_status", None),
        recording_processing_status=processing_status_val,
        recording_url=session.recording_url,
        transcript_url=session.transcript_url,
    )


def get_fellow_doubt_clearing_sessions(
    db: Session,
    current_user: User,
) -> list[DoubtClearingSessionSummary]:
    """
    Return unlocked doubt-clearing/additional recorded sessions for the
    Fellow's active cohort in reverse chronological order.
    """
    enrollment = get_active_enrollment_for_user(db, current_user.id)
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active cohort enrollment found for current Fellow.",
        )

    sessions = get_doubt_clearing_sessions_for_cohort(db, enrollment.cohort_id)
    return [_to_doubt_clearing_summary(session) for session in sessions]


def get_session_doubt_clearing_sessions(
    db: Session,
    current_user: User,
    session_id: UUID,
) -> list[DoubtClearingSessionSummary]:
    """
    Return unlocked doubt-clearing/additional recorded sessions linked to the
    specified regular session within the authenticated Fellow's active cohort.
    """
    enrollment = get_active_enrollment_for_user(db, current_user.id)
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active cohort enrollment found for current Fellow.",
        )

    parent_session = get_session_by_id_for_cohort(db, session_id, enrollment.cohort_id)
    if not parent_session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found.",
        )

    require_session_unlocked(parent_session)

    sessions = get_doubt_clearing_sessions_for_parent_session(
        db,
        enrollment.cohort_id,
        parent_session.session_number,
    )
    return [_to_doubt_clearing_summary(session) for session in sessions]


def get_discover_overview(db: Session, current_user: User) -> DiscoverOverviewResponse:
    enrollment = get_active_enrollment_for_user(db, current_user.id)
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active cohort enrollment found for current Fellow.",
        )

    cohort = enrollment.cohort
    phase = get_phase_by_code(db, cohort.program_id, code="DISCOVER")
    if not phase:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active DISCOVER phase not found.",
        )

    sessions = get_sessions_for_cohort(db, cohort.id, phase.id)
    curriculum_sessions = sorted(
        (
            session
            for session in sessions
            if 1 <= session.session_number <= 12
        ),
        key=lambda session: session.session_number,
    )
    total_sessions = len(curriculum_sessions)
    completed_sessions = sum(
        1
        for session in curriculum_sessions
        if session.status == SessionStatus.COMPLETED
    )
    percentage = (
        round((completed_sessions / total_sessions) * 100)
        if total_sessions > 0
        else 0
    )

    next_session_db = get_next_session_for_cohort(db, cohort.id, phase.id)
    next_session_summary = _to_session_summary(next_session_db) if next_session_db else None

    # Curriculum progress is independent from the operational next Session.
    current_week = 1
    first_incomplete_session = next(
        (
            session
            for session in curriculum_sessions
            if session.status != SessionStatus.COMPLETED
        ),
        None,
    )
    if first_incomplete_session and first_incomplete_session.week:
        current_week = first_incomplete_session.week.week_number
    elif total_sessions == 12 and completed_sessions == 12:
        current_week = phase.duration_weeks

    progress = DiscoverProgress(
        current_week=current_week,
        total_weeks=phase.duration_weeks,
        percentage=percentage,
        completed_sessions=completed_sessions,
        total_sessions=total_sessions,
    )

    return DiscoverOverviewResponse(
        phase=PhaseSummary(
            id=phase.id,
            code=phase.code,
            name=phase.name,
            development_role=phase.development_role,
            sequence=phase.sequence,
        ),
        cohort=CohortSummary(
            id=cohort.id,
            name=cohort.name,
            code=cohort.code,
            status=cohort.status.value if hasattr(cohort.status, "value") else str(cohort.status),
        ),
        progress=progress,
        next_session=next_session_summary,
    )


def get_discover_weeks(db: Session, current_user: User) -> list[DiscoverWeekResponse]:
    enrollment = get_active_enrollment_for_user(db, current_user.id)
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active cohort enrollment found for current Fellow.",
        )

    cohort = enrollment.cohort
    phase = get_phase_by_code(db, cohort.program_id, code="DISCOVER")
    if not phase:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active DISCOVER phase not found.",
        )

    weeks = get_weeks_for_phase(db, phase.id)
    sessions = get_sessions_for_cohort(db, cohort.id, phase.id)

    # Map sessions to weeks. If week_id is None (e.g. Session 0), attach it to Week 1
    week_sessions_map: dict[UUID, list] = {w.id: [] for w in weeks}
    unassigned_sessions = []

    for s in sessions:
        if s.week_id and s.week_id in week_sessions_map:
            week_sessions_map[s.week_id].append(s)
        else:
            unassigned_sessions.append(s)

    # Attach unassigned (induction Session 0) to Week 1 if available
    if weeks and unassigned_sessions:
        first_week_id = weeks[0].id
        week_sessions_map[first_week_id] = sorted(
            unassigned_sessions + week_sessions_map[first_week_id],
            key=lambda x: x.sequence,
        )

    # Fallback active week – used for weeks that have no sessions yet.
    next_session_db = get_next_session_for_cohort(db, cohort.id, phase.id)
    fallback_active_week_number = 1
    if next_session_db and next_session_db.week:
        fallback_active_week_number = next_session_db.week.week_number

    results = []
    for w in weeks:
        raw_sessions = week_sessions_map.get(w.id, [])
        w_sessions = [_to_session_summary(s) for s in raw_sessions]

        # -----------------------------------------------------------------
        # Determine week status from ACTUAL session completion in the DB.
        #
        # A week is "completed" only when ALL of its non-induction sessions
        # have status == COMPLETED in the raw database record.  Using raw
        # objects (before _to_session_summary can mask locked sessions)
        # ensures the week badge and the sidebar completion counter always
        # report the same truth.
        # -----------------------------------------------------------------
        non_induction_raw = [s for s in raw_sessions if s.session_number != 0]
        total_non_induction = len(non_induction_raw)
        completed_count = sum(1 for s in non_induction_raw if s.status == SessionStatus.COMPLETED)
        all_non_induction_done = total_non_induction > 0 and completed_count == total_non_induction

        if all_non_induction_done:
            week_status = "completed"
            status_badge = "Completed"
        elif w.week_number == fallback_active_week_number or completed_count > 0 or (w.week_number < fallback_active_week_number and not all_non_induction_done):
            week_status = "active"
            status_badge = "Current Week • In Progress" if w.week_number == fallback_active_week_number else "In Progress"
        elif w.week_number == fallback_active_week_number + 1:
            week_status = "upcoming"
            status_badge = "Upcoming"
        else:
            week_status = "locked"
            status_badge = "Locked"

        results.append(
            DiscoverWeekResponse(
                id=w.id,
                week_number=w.week_number,
                title=w.title,
                strategic_question=w.strategic_question,
                description=w.description,
                sequence=w.sequence,
                status=week_status,
                status_badge=status_badge,
                sessions=w_sessions,
            )
        )

    return results


def get_session_detail(db: Session, current_user: User, session_id: UUID) -> SessionDetailResponse:
    enrollment = get_active_enrollment_for_user(db, current_user.id)
    if not enrollment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active cohort enrollment found for current Fellow.",
        )

    session = get_session_by_id_for_cohort(db, session_id, enrollment.cohort_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found.",
        )

    require_session_unlocked(session)
    if not is_session_unlocked(session):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "This Session is locked and is not yet available."
            ),
        )

    return SessionDetailResponse(
        id=session.id,
        cohort_id=session.cohort_id,
        phase_id=session.phase_id,
        week_id=session.week_id,

        session_number=session.session_number,

        session_type=(
            session.session_type.value
            if hasattr(
                session.session_type,
                "value",
            )
            else str(session.session_type)
        ),

        session_category=(
            session.session_category.value
            if hasattr(session.session_category, "value")
            else str(getattr(session, "session_category", "regular"))
        ),

        related_session_number=getattr(session, "related_session_number", None),

        title=session.title,
        description=session.description,

        start_at=session.start_at,
        end_at=session.end_at,
        unlock_at=session.unlock_at,

        submission_enabled=(
            session.submission_enabled
        ),

        meeting_url=session.meeting_url,
        recording_url=session.recording_url,
        transcript_url=session.transcript_url,

        status=(
            session.status.value
            if hasattr(session.status, "value")
            else str(session.status)
        ),

        sequence=session.sequence,

        is_unlocked=True,

        has_recording=bool(
            session.recording_url
            or getattr(session, "recording_r2_key", None)
            or getattr(session, "tldv_meeting_id", None)
        ),

        has_transcript=bool(
            session.transcript_url or getattr(session, "tldv_meeting_id", None)
        ),

        tldv_meeting_id=getattr(session, "tldv_meeting_id", None),
        recording_status=getattr(session, "recording_status", None),
        recording_duration_seconds=getattr(session, "recording_duration_seconds", None),

        week_title=(
            session.week.title
            if session.week
            else None
        ),

        week_number=(
            session.week.week_number
            if session.week
            else None
        ),
    )



