"""
Shared helpers for targeted row-level backup, R2 integrity verification,
and safe cross-batch recording remediation.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any

from app.models.session import RecordingProcessingStatus, Session as DBSession
from app.services.r2_storage import copy_object, head_object, upload_bytes
from app.services.tldv import get_tldv_client

logger = logging.getLogger("scripts.remediation_helpers")


def snapshot_session_row(session: DBSession) -> dict[str, Any]:
    """Serialize a Session row's fields for targeted row-level backup."""
    return {
        "id": str(session.id),
        "cohort_id": str(session.cohort_id),
        "phase_id": str(session.phase_id),
        "week_id": str(session.week_id),
        "session_number": session.session_number,
        "session_category": (
            session.session_category.value
            if hasattr(session.session_category, "value")
            else str(session.session_category)
        ),
        "related_session_number": session.related_session_number,
        "title": session.title,
        "status": (
            session.status.value
            if hasattr(session.status, "value")
            else str(session.status)
        ),
        "is_unlocked": session.is_unlocked,
        "tldv_meeting_id": session.tldv_meeting_id,
        "recording_url": session.recording_url,
        "transcript_url": session.transcript_url,
        "recording_status": session.recording_status,
        "recording_duration_seconds": session.recording_duration_seconds,
        "transcript_data": session.transcript_data,
        "recording_r2_key": session.recording_r2_key,
        "recording_processing_status": (
            session.recording_processing_status.value
            if hasattr(session.recording_processing_status, "value")
            else str(session.recording_processing_status)
        ),
        "recording_processed_at": (
            session.recording_processed_at.isoformat()
            if session.recording_processed_at
            else None
        ),
        "recording_processing_error": session.recording_processing_error,
    }


def write_backup_file(backup_dir: str | Path, prefix: str, payload: dict[str, Any]) -> str:
    """Persist a targeted JSON backup file locally and best-effort to R2 backups."""
    out_dir = Path(backup_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"{prefix}_{ts}.json"
    out_path = out_dir / filename
    serialized = json.dumps(payload, indent=2, default=str)
    out_path.write_text(serialized, encoding="utf-8")

    try:
        upload_bytes(
            serialized.encode("utf-8"),
            f"remediation-backups/{filename}",
            content_type="application/json",
        )
    except Exception as exc:
        logger.debug("Skipping R2 backup upload for %s: %s", filename, exc)

    return str(out_path)


def verify_and_copy_r2(source_key: str, dest_key: str) -> dict[str, Any]:
    """
    Copy an R2 object and verify destination existence and exact byte length
    before any database mutation or source deletion occurs.
    """
    src_head = head_object(source_key)
    if src_head is None or int(src_head.get("content_length") or 0) <= 0:
        raise RuntimeError(f"Source R2 object missing or empty: {source_key}")

    copy_object(source_key, dest_key)

    dst_head = head_object(dest_key)
    if dst_head is None:
        raise RuntimeError(f"Destination R2 object missing after copy: {dest_key}")

    if int(dst_head.get("content_length") or 0) != int(src_head["content_length"]):
        raise RuntimeError(
            f"R2 copy size mismatch for {dest_key}: "
            f"expected {src_head['content_length']}, got {dst_head.get('content_length')}"
        )

    src_etag = str(src_head.get("etag") or "")
    dst_etag = str(dst_head.get("etag") or "")
    if src_etag and dst_etag and "-" not in src_etag and "-" not in dst_etag:
        if src_etag != dst_etag:
            raise RuntimeError(
                f"R2 copy checksum (ETag) mismatch for {dest_key}: "
                f"expected {src_etag}, got {dst_etag}"
            )

    return {
        "source_head": src_head,
        "dest_head": dst_head,
    }


def reset_session_recording_fields(session: DBSession) -> None:
    """
    Clear only recording/transcript/processing state on a Session row while
    preserving all academic metadata, resources, submissions, and progress.
    """
    session.tldv_meeting_id = None
    session.recording_url = None
    session.transcript_url = None
    session.recording_status = None
    session.recording_duration_seconds = None
    session.transcript_data = None
    session.recording_r2_key = None
    session.recording_processed_at = None
    session.recording_processing_error = None
    session.recording_processing_status = RecordingProcessingStatus.PENDING


def fetch_tldv_transcript_and_duration(
    meeting_id: str,
    *,
    existing_transcript: Any = None,
    existing_duration: int | None = None,
) -> tuple[Any, int | None]:
    """Fetch transcript segments and playback duration from tl;dv if missing."""
    transcript_payload = existing_transcript
    duration_seconds = existing_duration

    client = get_tldv_client()
    if client is None:
        return transcript_payload, duration_seconds

    if not transcript_payload:
        try:
            tr = client.get_transcript(meeting_id)
            segments = getattr(tr, "segments", None)
            if (
                getattr(tr, "status", None) == "ready"
                and isinstance(segments, list)
                and len(segments) > 0
            ):
                transcript_payload = [
                    {
                        "speaker": seg.speaker,
                        "text": seg.text,
                        "start_time": float(seg.start_time),
                        "end_time": float(seg.end_time),
                    }
                    for seg in segments
                ]
        except Exception as exc:
            logger.warning("Transcript fetch failed for %s: %s", meeting_id, exc)

    if not duration_seconds:
        try:
            pb = client.get_recording_playback(meeting_id)
            if pb.duration_seconds:
                duration_seconds = pb.duration_seconds
        except Exception as exc:
            logger.warning("Playback metadata fetch failed for %s: %s", meeting_id, exc)

    return transcript_payload, duration_seconds
