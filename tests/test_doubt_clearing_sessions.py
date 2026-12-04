"""Tests for Doubt Clearing Recorded Sessions API, batch isolation, and tl;dv sync."""

from datetime import date, datetime, timedelta, timezone
import os
import tempfile
from types import SimpleNamespace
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
from app.services.recording_jobs import get_pending_recording_candidates
from app.services.tldv import TLDVMeetingData
from scripts.discover_tldv_meetings import (
    _extract_cohort_batch_number,
    _is_candidate,
    _resolve_doubt_clearing_cohort,
    classify_tldv_meeting,
)
from scripts.remediate_session10_doubt_clearing import (
    audit_historical_mappings,
    remediate_session10,
    rollback_session10,
)
from scripts.remediate_session5_recording import (
    remediate_session5,
    rollback_session5,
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
    assert classify_tldv_meeting(m_b2_dc) == "doubt_clearing"

    # Bracketed (Additional Session...) variations (case, spacing, hyphen)
    for variant in (
        "DLIF Discover Batch 02 (Additional Session)|Review",
        "DLIF Discover Batch 02 (Additional Session-01)|Topic",
        "DLIF Discover Batch 02 (additional  session 1)|Topic",
    ):
        assert classify_tldv_meeting(
            TLDVMeetingData(meeting_id=f"var-{variant}", name=variant, duration_seconds=3600)
        ) == "doubt_clearing"

    # Legacy Revision / (Review) meetings MUST NOT be auto-classified as doubt_clearing
    assert classify_tldv_meeting(m_rev) != "doubt_clearing"
    assert classify_tldv_meeting(m_mod_rev) != "doubt_clearing"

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

    # Legacy Batch 1 override (verified Additional Session-02)
    m_legacy = TLDVMeetingData(
        meeting_id="6ae49bb7f065bd0013edc91e",
        name="DLIF-Discover Session 09(Additional Session-02)|Strategy Review",
        happened_at="Fri Oct 30 2026 13:30:00 GMT+0000",
        duration_seconds=6932,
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


def test_production_cohort_code_normalization_and_start_date_guard():
    """Exact production cohort names/codes ('DLIF'/'BATCH - 01', 'Gama'/'02') and start_date guard."""
    c_b1 = Cohort(
        id=uuid4(),
        program_id=uuid4(),
        name="DLIF",
        code="BATCH - 01",
        start_date=date(2026, 9, 17),
        status=CohortStatus.ACTIVE,
    )
    c_b2 = Cohort(
        id=uuid4(),
        program_id=uuid4(),
        name="Gama",
        code="02",
        start_date=date(2026, 11, 6),
        status=CohortStatus.ACTIVE,
    )
    cohorts = [c_b1, c_b2]

    # Normalized batch code variations
    for code_str, expected in [
        ("BATCH - 01", 1),
        ("Batch 01", 1),
        ("BATCH-01", 1),
        ("BATCH_01", 1),
        ("B01", 1),
        ("01", 1),
        ("1", 1),
        ("02", 2),
        ("2026", None),
    ]:
        probe = Cohort(id=uuid4(), program_id=uuid4(), name="DLIF", code=code_str)
        assert _extract_cohort_batch_number(probe) == expected

    # Verified historical Batch 1 Additional Session-02 resolves to DLIF (BATCH - 01)
    m_b1_add = TLDVMeetingData(
        meeting_id="6ae49bb7f065bd0013edc91e",
        name="DLIF-Discover Session 09(Additional Session-02)|Strategy Review",
        happened_at="2026-10-30T13:30:00Z",
        duration_seconds=6932,
    )
    resolved, reason = _resolve_doubt_clearing_cohort(m_b1_add, cohorts, {})
    assert resolved == c_b1 and reason is None

    # Batch 2 (Gama, code='02') resolves explicit Batch 02 title
    m_gama = TLDVMeetingData(
        meeting_id="m-gama-dc",
        name="DLIF Discover Batch 02 Doubt Clearing Session",
        happened_at="2026-11-20T13:30:00Z",
        duration_seconds=3600,
    )
    resolved_gama, reason_gama = _resolve_doubt_clearing_cohort(m_gama, cohorts, {})
    assert resolved_gama == c_b2 and reason_gama is None

    # Ambiguous duplicate Batch 1 cohorts must be rejected, never guessed chronologically
    c_b1_dup = Cohort(
        id=uuid4(),
        program_id=uuid4(),
        name="DLIF Extra",
        code="B01",
        start_date=date(2026, 9, 17),
        status=CohortStatus.ACTIVE,
    )
    m_dup = TLDVMeetingData(
        meeting_id="6ae49bb7f065bd0013edc91e",
        name="DLIF-Discover Session 09(Additional Session-02)|Strategy Review",
        happened_at="2026-10-30T13:30:00Z",
        duration_seconds=5000,
    )
    resolved_dup, reason_dup = _resolve_doubt_clearing_cohort(m_dup, [c_b1, c_b1_dup, c_b2], {})
    assert resolved_dup is None and "Multiple cohorts match Batch 1" in (reason_dup or "")

    # Regular discovery start_date guard: Oct 21 meeting cannot match Gama (start_date=2026-11-06)
    gama_s10 = DBSession(
        id=uuid4(),
        cohort_id=c_b2.id,
        phase_id=uuid4(),
        week_id=uuid4(),
        session_number=10,
        session_category=SessionCategory.REGULAR,
        session_type=SessionType.OUTPUT_REVIEW,
        title="Proposal Architecture",
        sequence=10,
    )
    gama_s10.cohort = c_b2
    oct21_b1_reg = TLDVMeetingData(
        meeting_id="6ad8c17478c58d0013c0750c",
        name="DLIF-Discover Session-10|Proposal Architecture",
        happened_at="2026-10-21T13:43:16.759Z",
        duration_seconds=4635,
    )
    assert _is_candidate(oct21_b1_reg, gama_s10, set()) is False

    # Timezone boundary checks for Asia/Kolkata (UTC+5:30) start_date=2026-11-06:
    # 2026-11-05T18:29:59Z == 2026-11-05 23:59:59 IST (predates start_date -> rejected)
    before_ist_midnight = TLDVMeetingData(
        meeting_id="m-before-ist",
        name="DLIF-Discover Session-10|Proposal Architecture",
        happened_at="2026-11-05T18:29:59Z",
        duration_seconds=4000,
    )
    assert _is_candidate(before_ist_midnight, gama_s10, set()) is False

    # 2026-11-05T19:00:00Z == 2026-11-06 00:30:00 IST (on start_date -> accepted)
    on_ist_start = TLDVMeetingData(
        meeting_id="m-on-ist",
        name="DLIF-Discover Session-10|Proposal Architecture",
        happened_at="2026-11-05T19:00:00Z",
        duration_seconds=4000,
    )
    assert _is_candidate(on_ist_start, gama_s10, set()) is True

    # Overlapping cohort date windows without batch label -> rejected as ambiguous
    windows = {
        c_b1.id: (datetime(2026, 9, 17, tzinfo=timezone.utc), datetime(2026, 12, 31, tzinfo=timezone.utc)),
        c_b2.id: (datetime(2026, 11, 6, tzinfo=timezone.utc), datetime(2026, 12, 31, tzinfo=timezone.utc)),
    }
    m_overlap = TLDVMeetingData(
        meeting_id="m-overlap-ambig",
        name="DLIF Doubt Clearing Session",
        happened_at="2026-11-20T13:30:00Z",
        duration_seconds=3600,
    )
    res_ov, reason_ov = _resolve_doubt_clearing_cohort(m_overlap, cohorts, windows)
    assert res_ov is None and "Ambiguous date window" in (reason_ov or "")


def test_session10_remediation_dry_run_and_execute(db_session: Session, monkeypatch):
    """Verify Session 10 remediation preserves R2, verifies size, is idempotent, and supports rollback."""
    os.makedirs("tmp", exist_ok=True)
    with tempfile.TemporaryDirectory(dir="tmp") as tmp_dir_str:
        _run_session10_remediation_assertions(db_session, monkeypatch, tmp_dir_str)


def _run_session10_remediation_assertions(db_session: Session, monkeypatch, tmp_path: str):
    from sqlalchemy import delete as sa_delete
    db_session.execute(sa_delete(Cohort).where(Cohort.code.in_(["BATCH - 01", "02"])))
    db_session.commit()

    program = Program(id=uuid4(), name="DLIF Prod Fixture", code=f"DLIF-REM-{uuid4().hex[:6]}")
    phase = Phase(id=uuid4(), program_id=program.id, name="DISCOVER", code="DISCOVER", development_role="THINK", sequence=1, is_active=True)
    db_session.add_all([program, phase])
    db_session.flush()

    b1 = Cohort(
        id=uuid4(),
        program_id=program.id,
        name="DLIF",
        code="BATCH - 01",
        start_date=date(2026, 9, 17),
        status=CohortStatus.ACTIVE,
    )
    b2 = Cohort(
        id=uuid4(),
        program_id=program.id,
        name="Gama",
        code="02",
        start_date=date(2026, 11, 6),
        status=CohortStatus.ACTIVE,
    )
    db_session.add_all([b1, b2])
    db_session.flush()

    w4 = Week(id=uuid4(), phase_id=phase.id, week_number=4, title="Week 4", sequence=4)
    db_session.add(w4)
    db_session.flush()

    b1_s10 = DBSession(
        id=uuid4(),
        cohort_id=b1.id,
        phase_id=phase.id,
        week_id=w4.id,
        session_number=10,
        session_category=SessionCategory.REGULAR,
        session_type=SessionType.OUTPUT_REVIEW,
        title="Proposal Architecture",
        status=SessionStatus.COMPLETED,
        sequence=10,
        is_unlocked=True,
        tldv_meeting_id="6ad8c17478c58d0013c0750c",
        recording_processing_status=RecordingProcessingStatus.READY,
    )
    b2_s10 = DBSession(
        id=uuid4(),
        cohort_id=b2.id,
        phase_id=phase.id,
        week_id=w4.id,
        session_number=10,
        session_category=SessionCategory.REGULAR,
        session_type=SessionType.OUTPUT_REVIEW,
        title="Proposal Architecture",
        description="Preserved academic description",
        status=SessionStatus.COMPLETED,
        sequence=10,
        is_unlocked=True,
        tldv_meeting_id="6adf55b9d523fd0013987cd4",
        recording_r2_key="recordings/placeholder/recording.mp4",
        recording_processing_status=RecordingProcessingStatus.READY,
    )
    db_session.add_all([b1_s10, b2_s10])
    db_session.commit()

    # In-memory R2 store with sizes
    r2_store: dict[str, dict[str, object]] = {
        f"recordings/{b2_s10.id}/recording.mp4": {"content_length": 123456, "etag": "abc", "last_modified": "2026-10-26", "content_type": "video/mp4"},
    }
    monkeypatch.setattr("scripts.remediation_helpers.head_object", lambda k: r2_store.get(k))
    monkeypatch.setattr("scripts.remediate_session10_doubt_clearing.head_object", lambda k: r2_store.get(k))
    monkeypatch.setattr("scripts.remediation_helpers.copy_object", lambda src, dst: r2_store.__setitem__(dst, dict(r2_store[src])) if src in r2_store else None)
    monkeypatch.setattr("scripts.remediate_session10_doubt_clearing.delete_object", lambda k: r2_store.pop(k, None))

    class _FakeTldvClient:
        def get_transcript(self, meeting_id: str):
            return SimpleNamespace(
                has_transcript=True,
                status="ready",
                segments=[SimpleNamespace(speaker="Nadia Shariff", text="Good evening.", start_time=1.0, end_time=3.0)],
            )

        def get_recording_playback(self, meeting_id: str):
            return SimpleNamespace(
                has_recording=True,
                status="ready",
                playback_url="https://example.invalid/mock.mp4",
                duration_seconds=6540,
            )

    monkeypatch.setattr("scripts.remediation_helpers.get_tldv_client", lambda: _FakeTldvClient())

    # Audit detects cross-batch misassociation
    audit = audit_historical_mappings(
        db_session,
        meetings_by_id={
            "6adf55b9d523fd0013987cd4": TLDVMeetingData(
                meeting_id="6adf55b9d523fd0013987cd4",
                name="DLIF-Discover Session 10(Review)|Proposal Architecture",
                happened_at="2026-10-26T13:30:00Z",
                duration_seconds=6540,
            )
        },
    )
    assert any(item["session_id"] == str(b2_s10.id) for item in audit)

    # 1. Dry-run makes zero DB or R2 mutations
    dry_plan = remediate_session10(db_session, execute=False, backup_dir=str(tmp_path), source_session_id=b2_s10.id)
    assert dry_plan["mode"] == "DRY_RUN"
    assert dry_plan["source_r2_exists"] is True
    assert dry_plan["transcript_segments_count"] == 1
    assert dry_plan["duration_seconds"] == 6540
    assert f"recordings/{b2_s10.id}/recording.mp4" in r2_store

    # 2. Simulate R2 copy size mismatch failure -> DB and source R2 remain untouched
    monkeypatch.setattr(
        "scripts.remediation_helpers.copy_object",
        lambda src, dst: r2_store.__setitem__(dst, {"content_length": 10, "etag": "bad"}),
    )
    try:
        remediate_session10(db_session, execute=True, backup_dir=str(tmp_path), source_session_id=b2_s10.id)
        assert False, "Expected size mismatch RuntimeError"
    except RuntimeError as exc:
        assert "size mismatch" in str(exc)
    db_session.refresh(b2_s10)
    assert b2_s10.tldv_meeting_id == "6adf55b9d523fd0013987cd4"
    assert f"recordings/{b2_s10.id}/recording.mp4" in r2_store

    # Restore valid copy_object and execute remediation
    monkeypatch.setattr("scripts.remediation_helpers.copy_object", lambda src, dst: r2_store.__setitem__(dst, dict(r2_store[src])) if src in r2_store else None)
    exec_res = remediate_session10(db_session, execute=True, backup_dir=str(tmp_path), source_session_id=b2_s10.id)
    assert exec_res["mode"] == "EXECUTE"
    assert exec_res["r2_copied"] is True
    assert exec_res["source_r2_deleted"] is True

    new_dc_id = exec_res["new_doubt_clearing_session_id"]
    assert f"recordings/{new_dc_id}/recording.mp4" in r2_store
    assert f"recordings/{b2_s10.id}/recording.mp4" not in r2_store

    db_session.refresh(b1_s10)
    db_session.refresh(b2_s10)
    assert b1_s10.tldv_meeting_id == "6ad8c17478c58d0013c0750c"
    assert b2_s10.description == "Preserved academic description"
    assert b2_s10.tldv_meeting_id is None
    assert b2_s10.recording_r2_key is None
    assert b2_s10.transcript_data is None
    assert b2_s10.recording_processing_status == RecordingProcessingStatus.PENDING

    # Pending recording jobs must NOT pick up cleared Batch 2 Session 10
    pending_ids = {s.id for s in get_pending_recording_candidates(db_session, limit=100)}
    assert b2_s10.id not in pending_ids

    # Repeated execution cleans up a stale old R2 object if a prior run crashed before delete
    r2_store[f"recordings/{b2_s10.id}/recording.mp4"] = {"content_length": 123456, "etag": "abc"}
    repeat_res = remediate_session10(db_session, execute=True, backup_dir=str(tmp_path), source_session_id=b2_s10.id)
    assert repeat_res["mode"] == "ALREADY_REMEDIATED"
    assert repeat_res["cleaned_stale_source_r2"] is True
    assert f"recordings/{b2_s10.id}/recording.mp4" not in r2_store

    # Rollback removes new doubt-clearing row & R2 copy, keeps Batch 2 isolated
    rb_res = rollback_session10(db_session, exec_res["backup_file"])
    assert rb_res["mode"] == "ROLLBACK"
    assert rb_res["removed_doubt_clearing_session"] is True
    assert rb_res["batch2_s10_kept_isolated"] is True
    assert f"recordings/{new_dc_id}/recording.mp4" not in r2_store
    db_session.refresh(b2_s10)
    assert b2_s10.tldv_meeting_id is None


def test_session5_remediation_dry_run_execute_and_rollback(db_session: Session, monkeypatch):
    """Verify Session 5 remediation archives Oct 9, promotes Oct 10 to Batch 1, and isolates Batch 2."""
    os.makedirs("tmp", exist_ok=True)
    with tempfile.TemporaryDirectory(dir="tmp") as tmp_dir_str:
        _run_session5_remediation_assertions(db_session, monkeypatch, tmp_dir_str)


def _run_session5_remediation_assertions(db_session: Session, monkeypatch, tmp_path: str):
    from sqlalchemy import delete as sa_delete
    db_session.execute(sa_delete(Cohort).where(Cohort.code.in_(["BATCH - 01", "02"])))
    db_session.commit()

    program = Program(id=uuid4(), name="DLIF Prod S5", code=f"DLIF-S5-{uuid4().hex[:6]}")
    phase = Phase(id=uuid4(), program_id=program.id, name="DISCOVER", code="DISCOVER", development_role="THINK", sequence=1, is_active=True)
    db_session.add_all([program, phase])
    db_session.flush()

    b1 = Cohort(id=uuid4(), program_id=program.id, name="DLIF", code="BATCH - 01", start_date=date(2026, 9, 17), status=CohortStatus.ACTIVE)
    b2 = Cohort(id=uuid4(), program_id=program.id, name="Gama", code="02", start_date=date(2026, 11, 6), status=CohortStatus.ACTIVE)
    db_session.add_all([b1, b2])
    db_session.flush()

    w2 = Week(id=uuid4(), phase_id=phase.id, week_number=2, title="Week 2", sequence=2)
    db_session.add(w2)
    db_session.flush()

    b1_s5 = DBSession(
        id=uuid4(),
        cohort_id=b1.id,
        phase_id=phase.id,
        week_id=w2.id,
        session_number=5,
        session_category=SessionCategory.REGULAR,
        session_type=SessionType.LEARN_WORK,
        title="What Would Have To Be True?",
        status=SessionStatus.COMPLETED,
        sequence=5,
        is_unlocked=True,
        tldv_meeting_id="6ac8ef76bc5e95001347e6a6",
        recording_duration_seconds=2916,
        recording_processing_status=RecordingProcessingStatus.READY,
    )
    b2_s5 = DBSession(
        id=uuid4(),
        cohort_id=b2.id,
        phase_id=phase.id,
        week_id=w2.id,
        session_number=5,
        session_category=SessionCategory.REGULAR,
        session_type=SessionType.LEARN_WORK,
        title="What Would Have To Be True?",
        description="Batch 2 Session 5 academic description",
        status=SessionStatus.COMPLETED,
        sequence=5,
        is_unlocked=True,
        tldv_meeting_id="6aca23e8119a8a001399e35b",
        recording_processing_status=RecordingProcessingStatus.READY,
    )
    db_session.add_all([b1_s5, b2_s5])
    db_session.commit()

    r2_store: dict[str, dict[str, object]] = {
        f"recordings/{b1_s5.id}/recording.mp4": {"content_length": 111111, "etag": "oct9"},
        f"recordings/{b2_s5.id}/recording.mp4": {"content_length": 222222, "etag": "oct10"},
    }
    monkeypatch.setattr("scripts.remediation_helpers.head_object", lambda k: r2_store.get(k))
    monkeypatch.setattr("scripts.remediate_session5_recording.head_object", lambda k: r2_store.get(k))
    monkeypatch.setattr("scripts.remediation_helpers.copy_object", lambda src, dst: r2_store.__setitem__(dst, dict(r2_store[src])) if src in r2_store else None)
    monkeypatch.setattr("scripts.remediate_session5_recording.delete_object", lambda k: r2_store.pop(k, None))

    class _FakeTldvClient:
        def get_transcript(self, meeting_id: str):
            return SimpleNamespace(
                has_transcript=True,
                status="ready",
                segments=[SimpleNamespace(speaker="Shrenik Parmar", text="Welcome to Oct 10.", start_time=1.0, end_time=4.0)],
            )

        def get_recording_playback(self, meeting_id: str):
            return SimpleNamespace(
                has_recording=True,
                status="ready",
                playback_url="https://example.invalid/oct10.mp4",
                duration_seconds=5672,
            )

    monkeypatch.setattr("scripts.remediation_helpers.get_tldv_client", lambda: _FakeTldvClient())

    # 1. Dry-run
    dry_res = remediate_session5(db_session, execute=False, backup_dir=str(tmp_path), program_id=program.id)
    assert dry_res["mode"] == "DRY_RUN"
    assert dry_res["duration_seconds"] == 5672
    assert dry_res["transcript_segments_count"] == 1

    # 2. Execute
    exec_res = remediate_session5(db_session, execute=True, backup_dir=str(tmp_path), program_id=program.id)
    assert exec_res["mode"] == "EXECUTE"
    assert exec_res["archived_oct9"] is True
    assert exec_res["copied_oct10"] is True
    assert exec_res["batch2_r2_deleted"] is True

    archive_key = f"recordings/{b1_s5.id}/archive/6ac8ef76bc5e95001347e6a6_recording.mp4"
    assert archive_key in r2_store
    assert r2_store[f"recordings/{b1_s5.id}/recording.mp4"]["content_length"] == 222222
    assert f"recordings/{b2_s5.id}/recording.mp4" not in r2_store

    db_session.refresh(b1_s5)
    db_session.refresh(b2_s5)
    assert b1_s5.tldv_meeting_id == "6aca23e8119a8a001399e35b"
    assert b1_s5.recording_duration_seconds == 5672
    assert isinstance(b1_s5.transcript_data, list) and len(b1_s5.transcript_data) == 1
    assert b2_s5.tldv_meeting_id is None
    assert b2_s5.description == "Batch 2 Session 5 academic description"
    assert b2_s5.recording_processing_status == RecordingProcessingStatus.PENDING

    # 3. Idempotent retry also cleans up a stale old Batch 2 R2 object if left behind
    r2_store[f"recordings/{b2_s5.id}/recording.mp4"] = {"content_length": 222222, "etag": "oct10"}
    repeat_res = remediate_session5(db_session, execute=True, backup_dir=str(tmp_path), program_id=program.id)
    assert repeat_res["mode"] == "ALREADY_REMEDIATED"
    assert repeat_res["cleaned_stale_source_r2"] is True
    assert f"recordings/{b2_s5.id}/recording.mp4" not in r2_store

    # 4. Rollback restores Batch 1 from archive without restoring Batch 2 cross-batch access
    rb_res = rollback_session5(db_session, exec_res["backup_file"])
    assert rb_res["mode"] == "ROLLBACK"
    assert rb_res["batch1_s5_restored_meeting_id"] == "6ac8ef76bc5e95001347e6a6"
    assert rb_res["batch1_r2_restored_from_archive"] is True
    assert rb_res["batch2_s5_kept_isolated"] is True
    assert r2_store[f"recordings/{b1_s5.id}/recording.mp4"]["content_length"] == 111111
    db_session.refresh(b2_s5)
    assert b2_s5.tldv_meeting_id is None


def test_worker_mode_settings_and_email_guard(monkeypatch):
    """Verify WORKER_MODE=true passes production Settings without SMTP and blocks send_email."""
    from app.core.config import Settings
    from app.services import email as email_service

    s = Settings(
        _env_file=None,
        environment="production",
        worker_mode=True,
        database_url="postgresql+psycopg://postgres:dummy@db.example.supabase.co:5432/postgres",
        secret_key="ci-dummy-secret-key-at-least-32-characters-long",
        frontend_base_url="https://fellow.degreelabs.com",
        email_from_address="notifications@degreelabs.com",
        email_from_name="DegreeLabs DLIF",
        email_backend="logging",
    )
    assert s.is_production is True
    assert s.worker_mode is True

    monkeypatch.setattr(email_service.settings, "worker_mode", True)
    try:
        email_service.send_email(
            to_address="test@example.com",
            subject="Test",
            html_body="<p>Hi</p>",
            text_body="Hi",
        )
        assert False, "Expected RuntimeError when WORKER_MODE=true"
    except RuntimeError as exc:
        assert "disabled" in str(exc).lower()
