"""
One-time safe remediation script for the cross-batch Session 5 recording mapping
(October 9 interrupted vs October 10 complete rescheduled recording).

Preserves both recordings in R2 (archiving the October 9 recording under
recordings/{batch1_s5_id}/archive/6ac8ef76bc5e95001347e6a6_recording.mp4),
promotes the complete October 10 recording (6aca23e8119a8a001399e35b) to Batch 1
Session 5, and clears Batch 2 Session 5's incorrect cross-batch association.

Default mode is strictly read-only (--dry-run). Pass --execute --yes to apply.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.session import SessionLocal
from app.models.cohort import Cohort
from app.models.session import (
    RecordingProcessingStatus,
    Session as DBSession,
    SessionCategory,
)
from app.services.r2_storage import delete_object, head_object
from scripts.discover_tldv_meetings import _extract_cohort_batch_number
from scripts.remediation_helpers import (
    fetch_tldv_transcript_and_duration,
    reset_session_recording_fields,
    snapshot_session_row,
    verify_and_copy_r2,
    write_backup_file,
)

logger = logging.getLogger("scripts.remediate_session5_recording")

DEFAULT_COMPLETE_MEETING_ID = "6aca23e8119a8a001399e35b"     # Oct 10, 2026 (complete)
DEFAULT_INTERRUPTED_MEETING_ID = "6ac8ef76bc5e95001347e6a6"  # Oct 9, 2026 (interrupted)


def remediate_session5(
    db: Session,
    *,
    execute: bool = False,
    backup_dir: str = "tmp/remediation_backups",
    program_id: UUID | None = None,
    complete_meeting_id: str = DEFAULT_COMPLETE_MEETING_ID,
    interrupted_meeting_id: str = DEFAULT_INTERRUPTED_MEETING_ID,
    fetch_tldv: bool = True,
) -> dict[str, Any]:
    """
    Safely move ``complete_meeting_id`` from Batch 2 Regular Session 5 to Batch 1
    Regular Session 5 while archiving Batch 1's interrupted Oct 9 R2 recording.
    """
    cohort_stmt = select(Cohort).order_by(Cohort.created_at.asc())
    if program_id is not None:
        cohort_stmt = cohort_stmt.where(Cohort.program_id == program_id)
    cohorts = db.scalars(cohort_stmt).all()

    b1_matches = [c for c in cohorts if _extract_cohort_batch_number(c) == 1]
    b2_matches = [c for c in cohorts if _extract_cohort_batch_number(c) == 2]
    if len(b1_matches) != 1 or len(b2_matches) != 1:
        raise RuntimeError(
            f"Expected 1 Batch 1 and 1 Batch 2 cohort, found "
            f"b1={len(b1_matches)}, b2={len(b2_matches)}."
        )
    batch1, batch2 = b1_matches[0], b2_matches[0]

    batch1_s5 = db.scalar(
        select(DBSession)
        .options(joinedload(DBSession.cohort))
        .where(
            DBSession.cohort_id == batch1.id,
            DBSession.session_category == SessionCategory.REGULAR,
            DBSession.session_number == 5,
        )
    )
    batch2_s5 = db.scalar(
        select(DBSession)
        .options(joinedload(DBSession.cohort))
        .where(
            DBSession.cohort_id == batch2.id,
            DBSession.session_category == SessionCategory.REGULAR,
            DBSession.session_number == 5,
        )
    )
    if batch1_s5 is None or batch2_s5 is None:
        raise RuntimeError("Could not locate both Batch 1 and Batch 2 regular Session 5 rows.")

    # Idempotency check: already remediated in DB, but still verify/clean stale Batch 2 R2 object
    if (
        batch1_s5.tldv_meeting_id == complete_meeting_id
        and batch2_s5.tldv_meeting_id is None
    ):
        b2_r2_key = f"recordings/{batch2_s5.id}/recording.mp4"
        b1_r2_key = f"recordings/{batch1_s5.id}/recording.mp4"
        stale_b2_head = head_object(b2_r2_key)
        b1_head = head_object(b1_r2_key)
        cleaned_stale = False
        if execute and stale_b2_head is not None:
            if b1_head is None or int(b1_head.get("content_length") or 0) <= 0:
                raise RuntimeError(
                    f"Cannot clean stale {b2_r2_key}: replacement {b1_r2_key} is missing or empty."
                )
            delete_object(b2_r2_key)
            cleaned_stale = True
        return {
            "mode": "ALREADY_REMEDIATED",
            "batch1_s5_id": str(batch1_s5.id),
            "batch2_s5_id": str(batch2_s5.id),
            "complete_meeting_id": complete_meeting_id,
            "stale_source_r2_present": stale_b2_head is not None,
            "cleaned_stale_source_r2": cleaned_stale,
        }

    if batch2_s5.tldv_meeting_id != complete_meeting_id:
        raise RuntimeError(
            f"Batch 2 Session 5 ({batch2_s5.id}) has tldv_meeting_id="
            f"{batch2_s5.tldv_meeting_id!r}, expected {complete_meeting_id!r}."
        )
    if batch1_s5.tldv_meeting_id not in (interrupted_meeting_id, None):
        raise RuntimeError(
            f"Batch 1 Session 5 ({batch1_s5.id}) has unexpected "
            f"tldv_meeting_id={batch1_s5.tldv_meeting_id!r}."
        )

    b2_r2_key = f"recordings/{batch2_s5.id}/recording.mp4"
    b1_r2_key = f"recordings/{batch1_s5.id}/recording.mp4"
    b1_archive_r2_key = (
        f"recordings/{batch1_s5.id}/archive/{interrupted_meeting_id}_recording.mp4"
    )

    b2_r2_head = head_object(b2_r2_key)
    b1_r2_head = head_object(b1_r2_key)

    transcript_payload = batch2_s5.transcript_data
    duration_seconds = batch2_s5.recording_duration_seconds
    if fetch_tldv:
        transcript_payload, duration_seconds = fetch_tldv_transcript_and_duration(
            complete_meeting_id,
            existing_transcript=transcript_payload,
            existing_duration=duration_seconds,
        )

    plan: dict[str, Any] = {
        "mode": "EXECUTE" if execute else "DRY_RUN",
        "batch1_s5_id": str(batch1_s5.id),
        "batch1_existing_meeting_id": batch1_s5.tldv_meeting_id,
        "batch1_r2_key": b1_r2_key,
        "batch1_r2_head": b1_r2_head,
        "batch1_archive_r2_key": b1_archive_r2_key,
        "batch2_s5_id": str(batch2_s5.id),
        "batch2_wrong_meeting_id": complete_meeting_id,
        "batch2_r2_key": b2_r2_key,
        "batch2_r2_head": b2_r2_head,
        "transcript_segments_count": len(transcript_payload) if isinstance(transcript_payload, list) else 0,
        "duration_seconds": duration_seconds,
    }

    if not execute:
        return plan

    backup_payload = {
        "script": "remediate_session5_recording",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "batch1_s5": snapshot_session_row(batch1_s5),
        "batch2_s5": snapshot_session_row(batch2_s5),
        "r2_metadata": {
            "batch1_r2_key": b1_r2_key,
            "batch1_r2_head": b1_r2_head,
            "batch1_archive_r2_key": b1_archive_r2_key,
            "batch2_r2_key": b2_r2_key,
            "batch2_r2_head": b2_r2_head,
        },
    }
    backup_path = write_backup_file(backup_dir, "session5_backup", backup_payload)
    plan["backup_file"] = backup_path

    # 1. Preserve Batch 1's interrupted Oct 9 R2 recording before overwriting b1_r2_key
    archived_oct9 = False
    if b1_r2_head is not None and int(b1_r2_head.get("content_length") or 0) > 0:
        if head_object(b1_archive_r2_key) is None:
            verify_and_copy_r2(b1_r2_key, b1_archive_r2_key)
        archived_oct9 = True

    # 2. Copy verified Oct 10 R2 recording from Batch 2 Session 5 -> Batch 1 Session 5
    copied_oct10 = False
    if b2_r2_head is not None and int(b2_r2_head.get("content_length") or 0) > 0:
        copy_info = verify_and_copy_r2(b2_r2_key, b1_r2_key)
        plan["copied_dest_head"] = copy_info["dest_head"]
        copied_oct10 = True

    # 3. Atomic DB update: clear Batch 2 recording fields first, flush, then update Batch 1
    reset_session_recording_fields(batch2_s5)
    db.flush()

    batch1_s5.tldv_meeting_id = complete_meeting_id
    batch1_s5.recording_duration_seconds = duration_seconds
    batch1_s5.transcript_data = transcript_payload
    batch1_s5.recording_r2_key = b1_r2_key if copied_oct10 else None
    batch1_s5.recording_processing_error = None
    batch1_s5.recording_processing_status = (
        RecordingProcessingStatus.READY
        if copied_oct10
        else RecordingProcessingStatus.PENDING
    )
    batch1_s5.recording_processed_at = (
        datetime.now(timezone.utc) if copied_oct10 else None
    )
    db.commit()

    # 4. Delete Batch 2's R2 object ONLY after DB commit & Batch 1 R2 verification
    if copied_oct10:
        delete_object(b2_r2_key)

    plan["archived_oct9"] = archived_oct9
    plan["copied_oct10"] = copied_oct10
    plan["batch2_r2_deleted"] = copied_oct10
    return plan


def rollback_session5(db: Session, backup_file: str | Path) -> dict[str, Any]:
    """
    Idempotent row-level rollback for Session 5.
    Restores Batch 1 Session 5 from the targeted backup and archive R2 key,
    while keeping Batch 2 Session 5 cleared (never restoring cross-batch access).
    """
    data = json.loads(Path(backup_file).read_text(encoding="utf-8"))
    b1_snap = data["batch1_s5"]
    b2_snap = data["batch2_s5"]
    r2_meta = data["r2_metadata"]

    batch1_s5 = db.get(DBSession, UUID(b1_snap["id"]))
    batch2_s5 = db.get(DBSession, UUID(b2_snap["id"]))
    if batch1_s5 is None or batch2_s5 is None:
        raise RuntimeError("Backup target session rows no longer exist.")

    # Never restore cross-batch access to Batch 2
    reset_session_recording_fields(batch2_s5)
    db.flush()

    archive_key = r2_meta["batch1_archive_r2_key"]
    b1_r2_key = r2_meta["batch1_r2_key"]
    restored_r2 = False
    if head_object(archive_key) is not None:
        verify_and_copy_r2(archive_key, b1_r2_key)
        restored_r2 = True

    batch1_s5.tldv_meeting_id = b1_snap["tldv_meeting_id"]
    batch1_s5.recording_duration_seconds = b1_snap["recording_duration_seconds"]
    batch1_s5.transcript_data = b1_snap["transcript_data"]
    batch1_s5.recording_r2_key = b1_snap["recording_r2_key"]
    batch1_s5.recording_processing_status = RecordingProcessingStatus(
        b1_snap["recording_processing_status"]
    )
    batch1_s5.recording_processing_error = b1_snap["recording_processing_error"]
    db.commit()

    return {
        "mode": "ROLLBACK",
        "batch1_s5_restored_meeting_id": batch1_s5.tldv_meeting_id,
        "batch1_r2_restored_from_archive": restored_r2,
        "batch2_s5_kept_isolated": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Safely remediate cross-batch Session 5 recording mapping."
    )
    parser.add_argument("--execute", action="store_true", help="Apply remediation (default is dry-run).")
    parser.add_argument("--yes", action="store_true", help="Skip interactive confirmation.")
    parser.add_argument("--backup-dir", default="tmp/remediation_backups")
    parser.add_argument("--rollback", default=None, help="Path to backup JSON to roll back Batch 1 safely.")
    args = parser.parse_args()

    with SessionLocal() as db:
        if args.rollback:
            res = rollback_session5(db, args.rollback)
            print(json.dumps(res, indent=2))
            return 0

        if args.execute and not args.yes:
            confirm = input("Type 'yes' to execute Session 5 remediation: ").strip().lower()
            if confirm != "yes":
                print("Aborted.")
                return 0

        res = remediate_session5(db, execute=args.execute, backup_dir=args.backup_dir)
        print(json.dumps(res, indent=2, default=str))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
