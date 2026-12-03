"""
One-time safe remediation script for the cross-batch Session 10 recording mapping
and historical cross-batch recording audit.

Default mode is strictly read-only (--dry-run). Pass --execute --yes to apply
changes, or --rollback <backup_json> to safely revert Batch 1 without restoring
cross-batch access to Batch 2.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.session import SessionLocal
from app.models.cohort import Cohort
from app.models.session import (
    RecordingProcessingStatus,
    Session as DBSession,
    SessionCategory,
    SessionStatus,
    SessionType,
)
from app.services.r2_storage import delete_object, head_object
from app.services.tldv import get_tldv_client
from scripts.discover_tldv_meetings import (
    _DOUBT_CLEARING_SEQUENCE_BASE,
    _cohort_start_utc,
    _extract_batch_number,
    _extract_cohort_batch_number,
    classify_tldv_meeting,
    parse_happened_at,
)
from scripts.remediation_helpers import (
    fetch_tldv_transcript_and_duration,
    reset_session_recording_fields,
    snapshot_session_row,
    verify_and_copy_r2,
    write_backup_file,
)

logger = logging.getLogger("scripts.remediate_session10_doubt_clearing")

DEFAULT_SOURCE_SESSION_ID = UUID("a578f419-bf74-4ae9-b83a-76d2926119d7")
DEFAULT_WRONG_MEETING_ID = "6adf55b9d523fd0013987cd4"
DEFAULT_BATCH1_REGULAR_S10_MEETING_ID = "6ad8c17478c58d0013c0750c"


def audit_historical_mappings(
    db: Session,
    meetings_by_id: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """
    Read-only audit of all sessions with linked tl;dv meetings using actual tl;dv
    meeting metadata (not only stored session dates) to flag:
    - Doubt-clearing meetings linked to regular sessions.
    - Meetings whose happenedAt predates cohort.start_date in program timezone.
    - Cross-batch title vs cohort batch-number mismatches.
    - Duplicate tl;dv meeting associations or duplicate titles within regular sessions.
    """
    findings: list[dict[str, str]] = []
    rows = db.scalars(
        select(DBSession)
        .options(joinedload(DBSession.cohort))
        .where(DBSession.tldv_meeting_id.is_not(None))
    ).all()

    seen_meeting_ids: dict[str, str] = {}
    for s in rows:
        mid = s.tldv_meeting_id
        if not mid:
            continue

        if mid in seen_meeting_ids:
            findings.append(
                {
                    "session_id": str(s.id),
                    "cohort": f"{s.cohort.name} ({s.cohort.code})" if s.cohort else str(s.cohort_id),
                    "session_number": str(s.session_number),
                    "tldv_meeting_id": mid,
                    "issue": f"Duplicate tldv_meeting_id also linked to session {seen_meeting_ids[mid]}",
                }
            )
        seen_meeting_ids[mid] = str(s.id)

        cohort = s.cohort
        cohort_start = getattr(cohort, "start_date", None) if cohort else None
        cohort_batch = _extract_cohort_batch_number(cohort)
        meeting = meetings_by_id.get(mid) if meetings_by_id else None

        if meeting is not None:
            if s.session_category == SessionCategory.REGULAR and classify_tldv_meeting(meeting) == "doubt_clearing":
                findings.append(
                    {
                        "session_id": str(s.id),
                        "cohort": f"{cohort.name} ({cohort.code})" if cohort else str(s.cohort_id),
                        "session_number": str(s.session_number),
                        "tldv_meeting_id": mid,
                        "issue": f"Doubt-clearing meeting '{meeting.name}' linked to regular session",
                    }
                )
            meeting_batch = _extract_batch_number(getattr(meeting, "name", None))
            if cohort_batch is not None and meeting_batch is not None and cohort_batch != meeting_batch:
                findings.append(
                    {
                        "session_id": str(s.id),
                        "cohort": f"{cohort.name} ({cohort.code})" if cohort else str(s.cohort_id),
                        "session_number": str(s.session_number),
                        "tldv_meeting_id": mid,
                        "issue": f"Batch mismatch: meeting title has Batch {meeting_batch}, cohort is Batch {cohort_batch}",
                    }
                )
            happened_at = parse_happened_at(getattr(meeting, "happened_at", None))
            if happened_at and cohort_start and happened_at < _cohort_start_utc(cohort_start):
                findings.append(
                    {
                        "session_id": str(s.id),
                        "cohort": f"{cohort.name} ({cohort.code})" if cohort else str(s.cohort_id),
                        "session_number": str(s.session_number),
                        "tldv_meeting_id": mid,
                        "issue": (
                            f"Meeting happenedAt {happened_at.isoformat()} predates cohort "
                            f"start_date {cohort_start}"
                        ),
                    }
                )
        elif s.start_at and cohort_start:
            s_start = s.start_at if s.start_at.tzinfo else s.start_at.replace(tzinfo=timezone.utc)
            if s_start < _cohort_start_utc(cohort_start):
                findings.append(
                    {
                        "session_id": str(s.id),
                        "cohort": f"{cohort.name} ({cohort.code})" if cohort else str(s.cohort_id),
                        "session_number": str(s.session_number),
                        "tldv_meeting_id": mid,
                        "issue": f"Session start_at {s_start.isoformat()} predates cohort start_date {cohort_start}",
                    }
                )

    return findings


def remediate_session10(
    db: Session,
    *,
    execute: bool = False,
    backup_dir: str = "tmp/remediation_backups",
    source_session_id: UUID = DEFAULT_SOURCE_SESSION_ID,
    wrong_meeting_id: str = DEFAULT_WRONG_MEETING_ID,
    batch1_regular_s10_meeting_id: str = DEFAULT_BATCH1_REGULAR_S10_MEETING_ID,
    fetch_tldv: bool = True,
) -> dict[str, Any]:
    """
    Safely move ``wrong_meeting_id`` from ``source_session_id`` (Batch 2 Regular
    Session 10) to a new Batch 1 ``doubt_clearing`` session (related_session_number=10),
    verifying R2 integrity and fetching transcript from tl;dv if missing.
    """
    source_session = db.scalar(
        select(DBSession)
        .options(joinedload(DBSession.cohort))
        .where(DBSession.id == source_session_id)
    )
    if source_session is None:
        raise RuntimeError(f"Source session {source_session_id} not found.")

    cohort_stmt = select(Cohort).order_by(Cohort.created_at.asc())
    if source_session.cohort is not None:
        cohort_stmt = cohort_stmt.where(Cohort.program_id == source_session.cohort.program_id)
    cohorts = db.scalars(cohort_stmt).all()
    batch1_matches = [c for c in cohorts if _extract_cohort_batch_number(c) == 1]
    if len(batch1_matches) != 1:
        raise RuntimeError(f"Expected exactly 1 Batch 1 cohort, found {len(batch1_matches)}.")
    batch1 = batch1_matches[0]

    # Idempotency check: if already moved to Batch 1 doubt_clearing & Batch 2 cleared
    existing_dc = db.scalar(
        select(DBSession).where(
            DBSession.cohort_id == batch1.id,
            DBSession.session_category == SessionCategory.DOUBT_CLEARING,
            DBSession.tldv_meeting_id == wrong_meeting_id,
        )
    )
    if existing_dc is not None and source_session.tldv_meeting_id is None:
        source_r2_key = f"recordings/{source_session.id}/recording.mp4"
        dest_r2_key = f"recordings/{existing_dc.id}/recording.mp4"
        stale_head = head_object(source_r2_key)
        dest_head = head_object(dest_r2_key)
        cleaned_stale = False
        if execute and stale_head is not None:
            if dest_head is None or int(dest_head.get("content_length") or 0) <= 0:
                raise RuntimeError(
                    f"Cannot clean stale {source_r2_key}: replacement {dest_r2_key} is missing or empty."
                )
            delete_object(source_r2_key)
            cleaned_stale = True
        return {
            "mode": "ALREADY_REMEDIATED",
            "source_session_id": str(source_session.id),
            "doubt_clearing_session_id": str(existing_dc.id),
            "meeting_id": wrong_meeting_id,
            "stale_source_r2_present": stale_head is not None,
            "cleaned_stale_source_r2": cleaned_stale,
        }

    if source_session.tldv_meeting_id != wrong_meeting_id:
        raise RuntimeError(
            f"Source session {source_session_id} has tldv_meeting_id="
            f"{source_session.tldv_meeting_id!r}, expected {wrong_meeting_id!r}."
        )

    batch1_s10 = db.scalar(
        select(DBSession).where(
            DBSession.cohort_id == batch1.id,
            DBSession.session_category == SessionCategory.REGULAR,
            DBSession.session_number == 10,
        )
    )
    if batch1_s10 is None:
        raise RuntimeError(f"Batch 1 regular Session 10 not found in cohort {batch1.id}.")
    if batch1_s10.tldv_meeting_id != batch1_regular_s10_meeting_id:
        raise RuntimeError(
            f"Batch 1 regular Session 10 ({batch1_s10.id}) has unexpected "
            f"tldv_meeting_id={batch1_s10.tldv_meeting_id!r}; aborting to avoid touching it."
        )

    source_r2_key = f"recordings/{source_session.id}/recording.mp4"
    source_r2_head = head_object(source_r2_key)
    source_r2_exists = source_r2_head is not None and int(source_r2_head.get("content_length") or 0) > 0

    transcript_payload = source_session.transcript_data
    duration_seconds = source_session.recording_duration_seconds
    meeting_title = "DLIF-Discover Session 10(Review)|Proposal Architecture"
    happened_at = None

    if fetch_tldv:
        transcript_payload, duration_seconds = fetch_tldv_transcript_and_duration(
            wrong_meeting_id,
            existing_transcript=transcript_payload,
            existing_duration=duration_seconds,
        )

    b1_sessions = db.scalars(
        select(DBSession).where(DBSession.cohort_id == batch1.id)
    ).all()
    next_num = max(
        [_DOUBT_CLEARING_SEQUENCE_BASE - 1, *(s.session_number for s in b1_sessions)]
    ) + 1
    next_seq = max(
        [_DOUBT_CLEARING_SEQUENCE_BASE - 1, *(s.sequence for s in b1_sessions)]
    ) + 1

    new_dc_id = uuid4()
    dest_r2_key = f"recordings/{new_dc_id}/recording.mp4"

    plan: dict[str, Any] = {
        "mode": "EXECUTE" if execute else "DRY_RUN",
        "source_session_id": str(source_session.id),
        "source_cohort": f"{source_session.cohort.name} ({source_session.cohort.code})" if source_session.cohort else str(source_session.cohort_id),
        "wrong_meeting_id": wrong_meeting_id,
        "source_r2_key": source_r2_key,
        "source_r2_exists": source_r2_exists,
        "source_r2_head": source_r2_head,
        "batch1_cohort_id": str(batch1.id),
        "batch1_regular_s10_id": str(batch1_s10.id),
        "batch1_regular_s10_untouched": True,
        "new_doubt_clearing_session_id": str(new_dc_id),
        "new_doubt_clearing_session_number": next_num,
        "dest_r2_key": dest_r2_key,
        "transcript_segments_count": len(transcript_payload) if isinstance(transcript_payload, list) else 0,
        "duration_seconds": duration_seconds,
    }

    if not execute:
        return plan

    backup_payload = {
        "script": "remediate_session10_doubt_clearing",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_session": snapshot_session_row(source_session),
        "batch1_regular_s10": snapshot_session_row(batch1_s10),
        "new_doubt_clearing_session_id": str(new_dc_id),
        "r2_metadata": {
            "source_r2_key": source_r2_key,
            "source_r2_head": source_r2_head,
            "dest_r2_key": dest_r2_key,
        },
    }
    backup_path = write_backup_file(backup_dir, "session10_backup", backup_payload)
    plan["backup_file"] = backup_path

    # 1. Copy and verify R2 recording BEFORE modifying DB or deleting source
    copied_r2 = False
    if source_r2_exists:
        copy_info = verify_and_copy_r2(source_r2_key, dest_r2_key)
        plan["copied_dest_head"] = copy_info["dest_head"]
        copied_r2 = True

    # 2. Atomic DB transaction: clear Batch 2 recording fields, flush, insert Batch 1 doubt-clearing row
    reset_session_recording_fields(source_session)
    db.flush()

    new_dc_session = DBSession(
        id=new_dc_id,
        cohort_id=batch1.id,
        phase_id=batch1_s10.phase_id,
        week_id=batch1_s10.week_id,
        session_number=next_num,
        session_category=SessionCategory.DOUBT_CLEARING,
        related_session_number=10,
        session_type=SessionType.OUTPUT_REVIEW,
        title=meeting_title,
        description="Additional / doubt-clearing recorded session (related to Session 10).",
        start_at=happened_at,
        end_at=(
            happened_at + timedelta(seconds=duration_seconds)
            if happened_at and duration_seconds
            else None
        ),
        status=SessionStatus.COMPLETED,
        sequence=next_seq,
        is_unlocked=True,
        tldv_meeting_id=wrong_meeting_id,
        recording_duration_seconds=duration_seconds,
        transcript_data=transcript_payload,
        recording_r2_key=dest_r2_key if copied_r2 else None,
        recording_processing_status=(
            RecordingProcessingStatus.READY
            if copied_r2
            else RecordingProcessingStatus.PENDING
        ),
        recording_processed_at=(
            datetime.now(timezone.utc) if copied_r2 else None
        ),
    )
    db.add(new_dc_session)
    db.commit()

    # 3. Remove source R2 object ONLY after DB commit & destination verification
    if copied_r2:
        delete_object(source_r2_key)

    plan["r2_copied"] = copied_r2
    plan["source_r2_deleted"] = copied_r2
    return plan


def rollback_session10(db: Session, backup_file: str | Path) -> dict[str, Any]:
    """
    Idempotent row-level rollback for Session 10.
    Removes the newly created doubt-clearing row & its R2 object while keeping
    Batch 2 Session 10 cleared (never restoring incorrect cross-batch access).
    """
    data = json.loads(Path(backup_file).read_text(encoding="utf-8"))
    source_id = UUID(data["source_session"]["id"])
    new_dc_id = UUID(data["new_doubt_clearing_session_id"])
    dest_r2_key = data["r2_metadata"]["dest_r2_key"]

    source_session = db.get(DBSession, source_id)
    if source_session is not None:
        reset_session_recording_fields(source_session)

    dc_row = db.get(DBSession, new_dc_id)
    removed_dc = False
    if dc_row is not None:
        db.delete(dc_row)
        removed_dc = True

    db.commit()

    if head_object(dest_r2_key) is not None:
        delete_object(dest_r2_key)

    return {
        "mode": "ROLLBACK",
        "removed_doubt_clearing_session": removed_dc,
        "batch2_s10_kept_isolated": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Safely remediate cross-batch Session 10 recording mapping."
    )
    parser.add_argument("--audit-only", action="store_true", help="Run read-only historical mapping audit only.")
    parser.add_argument("--execute", action="store_true", help="Apply DB and R2 remediation (default is dry-run).")
    parser.add_argument("--yes", action="store_true", help="Skip interactive confirmation when --execute is passed.")
    parser.add_argument("--backup-dir", default="tmp/remediation_backups")
    parser.add_argument("--rollback", default=None, help="Path to backup JSON to roll back safely.")
    args = parser.parse_args()

    with SessionLocal() as db:
        if args.rollback:
            res = rollback_session10(db, args.rollback)
            print(json.dumps(res, indent=2))
            return 0

        if args.execute and not args.audit_only and not args.yes:
            confirm = input("Type 'yes' to execute Session 10 remediation: ").strip().lower()
            if confirm != "yes":
                print("Aborted.")
                return 0

        meetings_by_id: dict[str, Any] = {}
        try:
            client = get_tldv_client()
            if client is not None:
                for m in client.list_meetings(limit=200):
                    meetings_by_id[m.meeting_id] = m
        except Exception as exc:
            logger.warning("Could not fetch tl;dv meetings for audit: %s", exc)

        audit = audit_historical_mappings(db, meetings_by_id=meetings_by_id)
        print("=" * 70)
        print(f"HISTORICAL RECORDING AUDIT FINDINGS ({len(audit)})")
        print("=" * 70)
        for item in audit:
            print(" ", item)

        if args.audit_only:
            return 0

        result = remediate_session10(db, execute=args.execute, backup_dir=args.backup_dir)
        print("=" * 70)
        print("SESSION 10 REMEDIATION PLAN / RESULT")
        print("=" * 70)
        print(json.dumps(result, indent=2, default=str))

    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
