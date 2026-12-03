"""Tests for Doubt Clearing Recorded Sessions API, batch isolation, and tl;dv sync."""

from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import create_access_token, hash_password
from app.models.auth_session import AuthSession
from app.models.cohort import Cohort, CohortStatus
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.phase import Phase
from app.models.program import Program
from app.models.session import (
    RecordingProcessingStatus,
    Session as DBSession,
    SessionCategory,
    SessionStatus,
    SessionType,
)
from app.models.user import AccountStatus, User, UserRole
from app.models.week import Week
from app.services.tldv import TLDVMeetingData
from scripts.discover_tldv_meetings import (
    _is_candidate,
    _resolve_doubt_clearing_cohort,
    classify_tldv_meeting,
)


def _create_authenticated_fellow(
    db: Session,
    cohort: Cohort,
    email_prefix: str,
) -> tuple[User, dict[str, str]]:
    user = User(
        id=uuid4(),
        first_name="Fellow",
        last_name=email_prefix.title(),
        email=f"{email_prefix}_{uuid4().hex[:8]}@degreelabs.com",
        password_hash=hash_password("ValidPass123!"),
        role=UserRole.FELLOW,
        account_status=AccountStatus.ACTIVE,
        is_active=True,
    )
    db.add(user)
    db.flush()

    db.add(
        Enrollment(
            id=uuid4(),
            user_id=user.id,
            cohort_id=cohort.id,
            enrollment_status=EnrollmentStatus.ACTIVE,
        )
    )

    now = datetime.now(timezone.utc)
    auth_session = AuthSession(
        id=uuid4(),
        user_id=user.id,
        current_refresh_token_hash=uuid4().hex + uuid4().hex,
        created_at=now,
        last_activity_at=now,
        refresh_token_expires_at=now + timedelta(hours=24),
        absolute_expires_at=now + timedelta(days=7),
    )
    db.add(auth_session)
    db.commit()

    token = create_access_token(
        subject=str(user.id),
        role=user.role.value,
        session_id=str(auth_session.id),
    )
    return user, {"Authorization": f"Bearer {token}"}


def _setup_two_batches(db: Session):
    program = Program(
        id=uuid4(),
        name=f"DLIF Program {uuid4().hex[:6]}",
        code=f"DLIF_{uuid4().hex[:6]}",
    )
    db.add(program)
    db.flush()

    phase = Phase(
        id=uuid4(),
        program_id=program.id,
        code="DISCOVER",
        name="DISCOVER",
        development_role="THINK",
        sequence=1,
        duration_weeks=4,
        is_active=True,
    )
    db.add(phase)
    db.flush()

    week1 = Week(
        id=uuid4(),
        phase_id=phase.id,
        week_number=1,
        title="DISCOVER THE REAL PROBLEM",
        sequence=1,
    )
    db.add(week1)
    db.flush()

    cohort_b1 = Cohort(
        id=uuid4(),
        program_id=program.id,
        name="Batch 01",
        code=f"B1_{uuid4().hex[:6]}",
        start_date=date(2026, 9, 15),
        end_date=date(2026, 11, 10),
        status=CohortStatus.ACTIVE,
    )
    cohort_b2 = Cohort(
        id=uuid4(),
        program_id=program.id,
        name="Batch 02",
        code=f"B2_{uuid4().hex[:6]}",
        start_date=date(2026, 11, 4),
        end_date=date(2026, 12, 30),
        status=CohortStatus.ACTIVE,
    )
    db.add_all([cohort_b1, cohort_b2])
    db.flush()

    # Regular session for Batch 1 and Batch 2
    reg_b1 = DBSession(
        id=uuid4(),
        cohort_id=cohort_b1.id,
        phase_id=phase.id,
        week_id=week1.id,
        session_number=1,
        session_type=SessionType.LEARN_WORK,
        session_category=SessionCategory.REGULAR,
        title="Batch 1 Regular Session 1",
        start_at=datetime(2026, 9, 23, 13, 30, tzinfo=timezone.utc),
        end_at=datetime(2026, 9, 23, 15, 0, tzinfo=timezone.utc),
        is_unlocked=True,
        status=SessionStatus.COMPLETED,
        sequence=1,
        recording_url="https://example.com/b1-regular-1",
    )
    reg_b1_s9 = DBSession(
        id=uuid4(),
        cohort_id=cohort_b1.id,
        phase_id=phase.id,
        week_id=week1.id,
        session_number=9,
        session_type=SessionType.OUTPUT_REVIEW,
        session_category=SessionCategory.REGULAR,
        title="Strategy Review",
        start_at=datetime(2026, 10, 19, 13, 30, tzinfo=timezone.utc),
        end_at=datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc),
        is_unlocked=True,
        status=SessionStatus.COMPLETED,
        sequence=9,
    )
    reg_b2 = DBSession(
        id=uuid4(),
        cohort_id=cohort_b2.id,
        phase_id=phase.id,
        week_id=week1.id,
        session_number=1,
        session_type=SessionType.LEARN_WORK,
        session_category=SessionCategory.REGULAR,
        title="Batch 2 Regular Session 1",
        start_at=datetime(2026, 11, 11, 13, 30, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc),
        is_unlocked=True,
        status=SessionStatus.COMPLETED,
        sequence=1,
        recording_url="https://example.com/b2-regular-1",
    )

    # Doubt-clearing sessions for Batch 1 (older + newer to verify reverse chronological sort)
    dc_b1_older = DBSession(
        id=uuid4(),
        cohort_id=cohort_b1.id,
        phase_id=phase.id,
        week_id=None,
        session_number=1001,
        session_type=SessionType.OUTPUT_REVIEW,
        session_category=SessionCategory.DOUBT_CLEARING,
        related_session_number=9,
        title="DLIF-Discover Session-09(Revision)|Strategy Review",
        start_at=datetime(2026, 10, 23, 13, 30, tzinfo=timezone.utc),
        end_at=datetime(2026, 10, 23, 14, 47, tzinfo=timezone.utc),
        recording_duration_seconds=4610,
        is_unlocked=True,
        status=SessionStatus.COMPLETED,
        sequence=1001,
        tldv_meeting_id=f"tldv-dc-b1-old-{uuid4().hex[:6]}",
        recording_processing_status=RecordingProcessingStatus.READY,
    )
    dc_b1_newer = DBSession(
        id=uuid4(),
        cohort_id=cohort_b1.id,
        phase_id=phase.id,
        week_id=None,
        session_number=1002,
        session_type=SessionType.LEARN_WORK,
        session_category=SessionCategory.DOUBT_CLEARING,
        related_session_number=9,
        title="DLIF-Discover Session 09(Additional Session-02)|Strategy Review",
        start_at=datetime(2026, 10, 30, 13, 30, tzinfo=timezone.utc),
        end_at=datetime(2026, 10, 30, 15, 25, tzinfo=timezone.utc),
        recording_duration_seconds=6932,
        is_unlocked=True,
        status=SessionStatus.COMPLETED,
        sequence=1002,
        tldv_meeting_id=f"tldv-dc-b1-new-{uuid4().hex[:6]}",
        recording_processing_status=RecordingProcessingStatus.READY,
    )

    # Doubt-clearing session for Batch 2
    dc_b2 = DBSession(
        id=uuid4(),
        cohort_id=cohort_b2.id,
        phase_id=phase.id,
        week_id=None,
        session_number=1001,
        session_type=SessionType.LEARN_WORK,
        session_category=SessionCategory.DOUBT_CLEARING,
        related_session_number=4,
        title="DLIF Discover Batch 02 Doubt Clearing Session 01",
        start_at=datetime(2026, 12, 3, 13, 30, tzinfo=timezone.utc),
        end_at=datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc),
        recording_duration_seconds=3600,
        is_unlocked=True,
        status=SessionStatus.COMPLETED,
        sequence=1001,
        tldv_meeting_id=f"tldv-dc-b2-{uuid4().hex[:6]}",
        recording_processing_status=RecordingProcessingStatus.READY,
    )

    db.add_all([reg_b1, reg_b1_s9, reg_b2, dc_b1_older, dc_b1_newer, dc_b2])
    db.commit()

    return {
        "cohort_b1": cohort_b1,
        "cohort_b2": cohort_b2,
        "reg_b1": reg_b1,
        "reg_b1_s9": reg_b1_s9,
        "reg_b2": reg_b2,
        "dc_b1_older": dc_b1_older,
        "dc_b1_newer": dc_b1_newer,
        "dc_b2": dc_b2,
    }


def test_doubt_clearing_sessions_api_isolation_and_ordering(client: TestClient, db: Session):
    data = _setup_two_batches(db)
    _, headers_b1 = _create_authenticated_fellow(db, data["cohort_b1"], "b1fellow")
    _, headers_b2 = _create_authenticated_fellow(db, data["cohort_b2"], "b2fellow")

    # 1. Batch 1 fellow gets only Batch 1 doubt-clearing sessions in reverse chronological order
    resp_b1 = client.get("/api/v1/fellow/doubt-clearing-sessions", headers=headers_b1)
    assert resp_b1.status_code == 200
    items_b1 = resp_b1.json()
    assert [item["id"] for item in items_b1] == [
        str(data["dc_b1_newer"].id),
        str(data["dc_b1_older"].id),
    ]
    assert items_b1[0]["recording_duration_seconds"] == 6932
    assert items_b1[0]["related_session_number"] == 9
    assert items_b1[0]["has_recording"] is True

    # 2. Batch 2 fellow gets only Batch 2 doubt-clearing sessions
    resp_b2 = client.get("/api/v1/fellow/doubt-clearing-sessions", headers=headers_b2)
    assert resp_b2.status_code == 200
    items_b2 = resp_b2.json()
    assert [item["id"] for item in items_b2] == [str(data["dc_b2"].id)]

    # 3. Cross-batch access to recording/transcript is denied (404)
    cross_rec = client.get(
        f"/api/v1/fellow/sessions/{data['dc_b2'].id}/recording",
        headers=headers_b1,
    )
    assert cross_rec.status_code == 404

    cross_tx = client.get(
        f"/api/v1/fellow/sessions/{data['dc_b1_newer'].id}/transcript",
        headers=headers_b2,
    )
    assert cross_tx.status_code == 404

    # 4. Regular endpoints exclude doubt-clearing sessions; doubt-clearing endpoint excludes regular sessions
    reg_sessions_b1 = client.get("/api/v1/fellow/sessions", headers=headers_b1)
    assert reg_sessions_b1.status_code == 200
    assert {s["id"] for s in reg_sessions_b1.json()} == {
        str(data["reg_b1"].id),
        str(data["reg_b1_s9"].id),
    }

    # 5. Session-specific doubt-clearing endpoint returns mapped recordings only
    s9_dc = client.get(
        f"/api/v1/fellow/sessions/{data['reg_b1_s9'].id}/doubt-clearing-sessions",
        headers=headers_b1,
    )
    assert s9_dc.status_code == 200
    assert [item["id"] for item in s9_dc.json()] == [
        str(data["dc_b1_newer"].id),
        str(data["dc_b1_older"].id),
    ]

    s1_dc = client.get(
        f"/api/v1/fellow/sessions/{data['reg_b1'].id}/doubt-clearing-sessions",
        headers=headers_b1,
    )
    assert s1_dc.status_code == 200
    assert s1_dc.json() == []

    # Batch 2 fellow cannot access Batch 1 session's doubt-clearing list
    cross_s9 = client.get(
        f"/api/v1/fellow/sessions/{data['reg_b1_s9'].id}/doubt-clearing-sessions",
        headers=headers_b2,
    )
    assert cross_s9.status_code == 404

    weeks_b1 = client.get("/api/v1/fellow/discover/weeks", headers=headers_b1)
    assert weeks_b1.status_code == 200
    week_session_ids = [s["id"] for w in weeks_b1.json() for s in w["sessions"]]
    assert str(data["reg_b1"].id) in week_session_ids
    assert str(data["dc_b1_newer"].id) not in week_session_ids
    assert str(data["dc_b1_older"].id) not in week_session_ids


def test_tldv_classification_and_regular_guard():
    # Additional / doubt-clearing meetings
    m_add = TLDVMeetingData(
        meeting_id="6ae49bb7f065bd0013edc91e",
        name="DLIF-Discover Session 09(Additional Session-02)|Strategy Review",
        duration_seconds=6932,
    )
    m_rev = TLDVMeetingData(
        meeting_id="6adb6138ce7b1800134b914d",
        name="DLIF-Discover Session-09(Revision)|Strategy Review",
        duration_seconds=4610,
    )
    m_mod_rev = TLDVMeetingData(
        meeting_id="6adf55b9d523fd0013987cd4",
        name="DLIF-Discover Session 10(Review)|Proposal Architecture",
        duration_seconds=6540,
    )
    m_b2_dc = TLDVMeetingData(
        meeting_id="future-dc-b2",
        name="DLIF Discover Batch 02 Doubt Clearing Session 01",
        duration_seconds=3600,
    )

    assert classify_tldv_meeting(m_add) == "doubt_clearing"
    assert classify_tldv_meeting(m_rev) == "doubt_clearing"
    assert classify_tldv_meeting(m_mod_rev) == "doubt_clearing"
    assert classify_tldv_meeting(m_b2_dc) == "doubt_clearing"

    # Regular sessions containing "Review" in canonical titles MUST stay regular
    m_reg_s6 = TLDVMeetingData(
        meeting_id="reg-s6",
        name="DLIF-Discover Session-06|Strategic Choice Review",
        duration_seconds=5599,
    )
    m_reg_s3_b2 = TLDVMeetingData(
        meeting_id="reg-s3-b2",
        name="DLIF Discover Batch-02 Session 3|Business Diagnosis & Problem Framework Pack Review",
        duration_seconds=5132,
    )
    assert classify_tldv_meeting(m_reg_s6) == "regular"
    assert classify_tldv_meeting(m_reg_s3_b2) == "regular"

    # Unrelated meetings MUST be excluded
    m_interview = TLDVMeetingData(
        meeting_id="int-1",
        name="Personal Interview @degreelabs (DLIF) (Bhoomi G)",
        duration_seconds=1792,
    )
    m_internal = TLDVMeetingData(
        meeting_id="int-2",
        name="DGL Team - weekly output review",
        duration_seconds=1581,
    )
    assert classify_tldv_meeting(m_interview) == "unrelated"
    assert classify_tldv_meeting(m_internal) == "unrelated"

    # Guard: doubt-clearing meeting must NEVER match a regular Session 2 or Session 9
    reg_s2 = DBSession(id=uuid4(), session_number=2, title="Problem Framing & Diagnosis")
    reg_s9 = DBSession(id=uuid4(), session_number=9, title="Strategy Review")
    assert _is_candidate(m_add, reg_s2, set()) is False
    assert _is_candidate(m_add, reg_s9, set()) is False


def test_doubt_clearing_batch_resolution():
    c1 = Cohort(id=uuid4(), program_id=uuid4(), name="Batch 01", code="B1")
    c2 = Cohort(id=uuid4(), program_id=uuid4(), name="Batch 02", code="B2")
    c3 = Cohort(id=uuid4(), program_id=uuid4(), name="Batch 03", code="B3")
    cohorts = [c1, c2, c3]

    # Legacy Batch 1 override
    m_legacy = TLDVMeetingData(
        meeting_id="6adb6138ce7b1800134b914d",
        name="DLIF-Discover Session-09(Revision)|Strategy Review",
        happened_at="Fri Oct 23 2026 13:30:00 GMT+0000",
        duration_seconds=4610,
    )
    resolved, reason = _resolve_doubt_clearing_cohort(m_legacy, cohorts, {})
    assert resolved == c1 and reason is None

    # Explicit Batch 02 / Batch 03 in title
    m_b2 = TLDVMeetingData(
        meeting_id="m-b2",
        name="DLIF Discover Batch 02 Doubt Clearing",
        happened_at="Thu Dec 03 2026 13:30:00 GMT+0000",
        duration_seconds=3600,
    )
    resolved2, _ = _resolve_doubt_clearing_cohort(m_b2, cohorts, {})
    assert resolved2 == c2

    m_b3 = TLDVMeetingData(
        meeting_id="m-b3",
        name="DLIF Discover Batch 03 Additional Session-01",
        happened_at="Thu Jan 15 2027 13:30:00 GMT+0000",
        duration_seconds=3600,
    )
    resolved3, _ = _resolve_doubt_clearing_cohort(m_b3, cohorts, {})
    assert resolved3 == c3

    # Unmapped / ambiguous meeting logs for manual review instead of guessing
    m_unknown = TLDVMeetingData(
        meeting_id="m-unk",
        name="DLIF Doubt Clearing Session",
        happened_at="Thu Dec 03 2026 13:30:00 GMT+0000",
        duration_seconds=3600,
    )
    resolved_unk, reason_unk = _resolve_doubt_clearing_cohort(m_unknown, cohorts, {})
    assert resolved_unk is None and reason_unk is not None
