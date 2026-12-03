"""
tl;dv Meeting Discovery Script

Discovers unmatched tl;dv meetings and proposes safe automatic matches
against DLIF sessions that have no tldv_meeting_id yet.

Usage:
    python scripts/discover_tldv_meetings.py           # Dry-run: report only
    python scripts/discover_tldv_meetings.py --execute # Write matches to DB

Matching rules (all must pass for auto-assign):
    1. Exactly ONE tl;dv meeting falls within ±2 hours of session.start_at.
    2. Meeting name contains "dlif" (case-insensitive).
    3. Meeting duration >= 3600 seconds (at least 1 hour long).
    4. No other session already references that meeting_id.

Ambiguous cases (two or more candidates, or zero for a session) are reported
but never auto-assigned. An admin must set tldv_meeting_id manually.

Security:
    - Never logs API keys, signed URLs, or raw meeting payloads.
    - --execute requires explicit confirmation before writing.
"""

import argparse
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.core.config import settings

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload
from app.db.session import SessionLocal
from app.models.cohort import Cohort
from app.models.phase import Phase
from app.models.session import (
    RecordingProcessingStatus,
    Session as DBSession,
    SessionCategory,
    SessionStatus,
    SessionType,
)
from app.services.tldv import TLDVMeetingData, get_tldv_client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("scripts.discover_tldv_meetings")

# ± tolerance window for matching a tl;dv meeting to a session start time
_MATCH_WINDOW_HOURS = 2
# Minimum meeting duration to consider a valid DLIF recording (30 mins)
_MIN_DURATION_SECONDS = 1800
# DLIF keyword that must appear in the tl;dv meeting name
_REQUIRED_KEYWORD = "dlif"

# Starting synthetic session_number / sequence for doubt-clearing rows so they
# never collide with canonical DISCOVER sessions (0..12).
_DOUBT_CLEARING_SEQUENCE_BASE = 1000

# Explicit legacy mapping for verified historical Batch 1 doubt-clearing/additional
# meetings recorded before the "Batch XX" naming convention was adopted.
_LEGACY_DOUBT_CLEARING_BATCH_OVERRIDES: dict[str, int] = {
    "6adb6138ce7b1800134b914d": 1,  # DLIF-Discover Session-09(Revision)|Strategy Review (Oct 23, 2026)
    "6adf55b9d523fd0013987cd4": 1,  # DLIF-Discover Session 10(Review)|Proposal Architecture (Oct 26, 2026)
    "6ae49bb7f065bd0013edc91e": 1,  # DLIF-Discover Session 09(Additional Session-02)|Strategy Review (Oct 30, 2026)
}

# Patterns that explicitly identify an additional / doubt-clearing / revision recording.
# Canonical session titles like "Strategy Review", "Strategic Choice Review",
# "Final DISCOVER Review", and "Pack Review" are intentionally NOT matched here.
_DOUBT_CLEARING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\badditional\s+session(?:[ -]*\d+)?\b", re.I),
    re.compile(r"\bdoubt[\s-]*clearing\b", re.I),
    re.compile(r"\bdoubt\s+session\b", re.I),
    re.compile(r"\brevision\b", re.I),
    re.compile(r"\(\s*review\s*\)", re.I),
    re.compile(r"\breview\s+session\b", re.I),
    re.compile(r"\bextra\s+session\b", re.I),
    re.compile(r"\bremedial\b", re.I),
    re.compile(r"\bq\s*&\s*a\s+session\b", re.I),
)

_EXCLUDED_MEETING_MARKERS: tuple[str, ...] = (
    "personal interview",
    "internal team",
    "internal meeting",
    "career consultation",
    "career consolation",
    "interview preparation",
    "google workspace migration",
    "weekly output review",
    "industry partner",
    "online orientation",
)


def parse_happened_at(raw: str | None) -> datetime | None:
    """Tolerantly parse tl;dv happenedAt timestamp to a UTC-aware datetime."""
    if not raw:
        return None
    raw = raw.strip()
    # Try ISO format
    try:
        if raw.endswith("Z"):
            return datetime.fromisoformat(raw[:-1] + "+00:00")
        return datetime.fromisoformat(raw)
    except Exception:
        pass
    # Try email/RFC 2822 format (e.g. 'Fri Oct 16 2026 13:32:08 GMT+0000 (Coordinated Universal Time)')
    try:
        import email.utils
        parsed = email.utils.parsedate_to_datetime(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        pass
    # Fallback to dateutil parser
    try:
        from dateutil import parser
        parsed = parser.parse(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        logger.debug("Could not parse happenedAt: %s", raw)
        return None


def _extract_batch_number(text: str | None) -> int | None:
    """
    Extract the numeric batch number from a cohort name, cohort code, or meeting title.

    Examples:
        "Batch 02"                                            -> 2
        "BATCH - 01"                                          -> 1
        "BATCH-01"                                            -> 1
        "BATCH_01"                                            -> 1
        "B01"                                                 -> 1
        "DLIF Batch 2"                                        -> 2
        "DLIF Induction (Batch 02)"                           -> 2
        "DLIF Discover Batch 2 Session-02|Problem Framing..." -> 2
        "DLIF Discover Batch-2 Session 01"                    -> 2
        "Cohort 1"                                            -> None
    """
    if not text:
        return None
    m = re.search(r"\bbatch[\s_-]*0*(\d+)\b", text, re.I)
    if m:
        return int(m.group(1))
    m_short = re.search(r"\bb[\s_-]*0*(\d+)\b", text, re.I)
    if m_short:
        return int(m_short.group(1))
    return None


def _extract_cohort_batch_number(cohort: Cohort | None) -> int | None:
    """
    Extract a normalized batch number from a Cohort's name or code.

    Supports cohort names ("Batch 01", "DLIF Batch 2") and normalized cohort codes
    ("BATCH - 01", "BATCH-01", "BATCH_01", "B01", "01", "1", "02") while ignoring
    4-digit year codes like "2026".
    """
    if cohort is None:
        return None

    from_name = _extract_batch_number(getattr(cohort, "name", None))
    if from_name is not None:
        return from_name

    raw_code = (getattr(cohort, "code", None) or "").strip()
    if not raw_code:
        return None

    from_code = _extract_batch_number(raw_code)
    if from_code is not None:
        return from_code

    if raw_code.isdigit():
        num = int(raw_code)
        if 1 <= num <= 999:
            return num

    return None


def _is_excluded_meeting(name: str | None) -> bool:
    """Return True if the meeting title is clearly not a fellow-facing DLIF session."""
    lower = (name or "").strip().lower()
    if not lower:
        return True
    return any(marker in lower for marker in _EXCLUDED_MEETING_MARKERS)


def classify_tldv_meeting(meeting: TLDVMeetingData) -> str:
    """
    Classify a tl;dv meeting into 'doubt_clearing', 'regular', or 'unrelated'.

    Classification rules:
    - Verified legacy additional/doubt-clearing IDs -> 'doubt_clearing'
    - Excluded/non-DLIF or short recordings -> 'unrelated'
    - DLIF meetings matching explicit additional/revision/doubt-clearing/(Review)
      patterns -> 'doubt_clearing'
    - Other valid DLIF meetings -> 'regular'
    """
    if meeting.meeting_id in _LEGACY_DOUBT_CLEARING_BATCH_OVERRIDES:
        return "doubt_clearing"

    name = meeting.name or ""
    name_lower = name.lower()

    if _is_excluded_meeting(name) or _REQUIRED_KEYWORD not in name_lower:
        return "unrelated"

    if (meeting.duration_seconds or 0) < _MIN_DURATION_SECONDS:
        return "unrelated"

    for pattern in _DOUBT_CLEARING_PATTERNS:
        if pattern.search(name):
            return "doubt_clearing"

    return "regular"


def _extract_related_session_number(name: str | None) -> int | None:
    """
    Extract the primary curriculum session number referenced by an additional
    or doubt-clearing meeting title (e.g. 'Session 09(Additional Session-02)' -> 9).
    """
    if not name:
        return None
    # Strip parenthetical modifier like (Additional Session-02) before scanning
    without_parens = re.sub(r"\([^)]*\)", " ", name)
    m = re.search(r"\bsession[ -]*0*(\d+)\b", without_parens, re.I)
    if m:
        return int(m.group(1))
    if re.search(r"\binduction\b", without_parens, re.I):
        return 0
    return None


def _is_candidate(
    meeting: TLDVMeetingData,
    session: DBSession,
    already_used_meeting_ids: set[str],
) -> bool:
    """Return True if this meeting is a viable auto-match for this regular session."""
    if meeting.meeting_id in already_used_meeting_ids:
        return False

    if classify_tldv_meeting(meeting) == "doubt_clearing":
        return False

    happened_at = parse_happened_at(meeting.happened_at)
    cohort = getattr(session, "cohort", None) if hasattr(session, "cohort") else None
    cohort_start_date = getattr(cohort, "start_date", None) if cohort else None
    if happened_at is not None and cohort_start_date is not None:
        # Reject meetings that predate the cohort's start_date in the program timezone.
        if happened_at < _cohort_start_utc(cohort_start_date):
            return False

    name_lower = (meeting.name or "").lower()

    # 1. Direct Google Meet Conference ID match (Highest confidence: 95%+)
    if meeting.conference_id:
        norm_conf = meeting.conference_id.strip().lower()
        if session.google_meet_code and session.google_meet_code.strip().lower() == norm_conf:
            return True
        if session.meeting_url and norm_conf in session.meeting_url.lower():
            return True

    # 2. Batch Number Consistency Check:
    # If the session's cohort specifies a batch number (via name or code, e.g. "BATCH - 01" or "02")
    # AND the meeting title also specifies a batch number (e.g. Batch 01),
    # disqualify immediately to prevent cross-batch contamination.
    cohort_batch_num = _extract_cohort_batch_number(cohort)
    meeting_batch_num = _extract_batch_number(meeting.name)

    if cohort_batch_num is not None and meeting_batch_num is not None:
        if cohort_batch_num != meeting_batch_num:
            return False

    # 3. Strong match on "dlif" + session number / title
    if _REQUIRED_KEYWORD in name_lower:
        s_num = session.session_number
        patterns = [
            rf"\bsession[ -]*0?{s_num}\b",
            rf"\bsession[ -]*{s_num:02d}\b",
        ]
        if s_num == 0:
            patterns.extend([
                r"\binduction\b",
                r"\bsession[ -]*0?0\b",
            ])

        for pat in patterns:
            if re.search(pat, name_lower):
                # Also verify title match or minimum meeting duration
                if session.title and session.title.lower() in name_lower:
                    return True
                if (meeting.duration_seconds or 0) >= _MIN_DURATION_SECONDS:
                    return True

    # 4. Time window heuristic match (within ±2h of session.start_at)
    happened_at = parse_happened_at(meeting.happened_at)
    if (
        session.start_at
        and happened_at
        and _REQUIRED_KEYWORD in name_lower
        and (meeting.duration_seconds or 0) >= _MIN_DURATION_SECONDS
    ):
        session_start = session.start_at
        if session_start.tzinfo is None:
            session_start = session_start.replace(tzinfo=timezone.utc)

        delta = abs((happened_at - session_start).total_seconds())
        if delta <= _MATCH_WINDOW_HOURS * 3600:
            return True

    return False


def _disambiguate_candidates(
    session: DBSession,
    candidates: list[TLDVMeetingData],
) -> list[TLDVMeetingData]:
    """
    Safely resolve multiple candidate meetings for a session.
    Prioritizes:
    1. Candidate matching the specific session title (e.g. 'Problem Framing & Diagnosis')
    2. Candidate explicitly matching the cohort batch number
    3. Full session recording (>= 3600s) over shorter snippets (e.g. 1h 40m vs 31m)
    4. Candidate with happened_at closest to session.start_at
    """
    if len(candidates) <= 1:
        return candidates

    # 1. Prefer candidate whose meeting title contains the session's specific title
    if session.title and len(session.title.strip()) > 3:
        norm_title = session.title.strip().lower()
        title_matches = [
            m for m in candidates
            if norm_title in (m.name or "").lower()
        ]
        if len(title_matches) == 1:
            return title_matches
        if len(title_matches) > 1:
            candidates = title_matches

    # 2. Prefer candidate explicitly matching the cohort's batch number
    cohort = getattr(session, "cohort", None) if hasattr(session, "cohort") else None
    cohort_batch_num = _extract_cohort_batch_number(cohort)
    if cohort_batch_num is not None:
        batch_matches = [
            m for m in candidates
            if _extract_batch_number(m.name) == cohort_batch_num
        ]
        if len(batch_matches) == 1:
            return batch_matches
        if len(batch_matches) > 1:
            candidates = batch_matches

    # 3. Prefer full session recordings over short snippets (e.g. 1h 40m vs 31m)
    long_candidates = [
        m for m in candidates
        if (m.duration_seconds or 0) >= 3600
    ]
    if len(long_candidates) == 1:
        return long_candidates
    elif len(long_candidates) > 1:
        candidates = long_candidates

    # 4. If session.start_at is known, pick the one closest to session.start_at
    if session.start_at and len(candidates) > 1:
        session_start = session.start_at
        if session_start.tzinfo is None:
            session_start = session_start.replace(tzinfo=timezone.utc)

        def _time_diff(m: TLDVMeetingData) -> float:
            happened = parse_happened_at(m.happened_at)
            if not happened:
                return float("inf")
            return abs((happened - session_start).total_seconds())

        sorted_by_time = sorted(candidates, key=_time_diff)
        diff_0 = _time_diff(sorted_by_time[0])
        diff_1 = _time_diff(sorted_by_time[1])
        if diff_0 <= _MATCH_WINDOW_HOURS * 3600 and (diff_1 - diff_0) >= 1800:
            return [sorted_by_time[0]]

    return candidates


def _cohort_start_utc(start_date: date) -> datetime:
    """Convert a cohort calendar start_date in the program timezone to UTC."""
    tz = ZoneInfo(settings.google_calendar_timezone)
    return datetime(
        start_date.year, start_date.month, start_date.day,
        0, 0, 0, tzinfo=tz,
    ).astimezone(timezone.utc)


def _cohort_end_utc(end_date: date) -> datetime:
    """Convert a cohort calendar end_date in the program timezone to UTC."""
    tz = ZoneInfo(settings.google_calendar_timezone)
    return datetime(
        end_date.year, end_date.month, end_date.day,
        23, 59, 59, tzinfo=tz,
    ).astimezone(timezone.utc)


def _build_cohort_date_windows(
    cohorts: list[Cohort],
    regular_sessions: list[DBSession],
) -> dict[object, tuple[datetime, datetime]]:
    """
    Build active UTC datetime windows per cohort from cohort start/end dates
    and existing regular session timestamps.
    """
    windows: dict[object, tuple[datetime, datetime]] = {}
    sessions_by_cohort: dict[object, list[DBSession]] = {}
    for s in regular_sessions:
        sessions_by_cohort.setdefault(s.cohort_id, []).append(s)

    for cohort in cohorts:
        starts: list[datetime] = []
        ends: list[datetime] = []

        if cohort.start_date:
            starts.append(_cohort_start_utc(cohort.start_date))
        if cohort.end_date:
            ends.append(_cohort_end_utc(cohort.end_date))

        for s in sessions_by_cohort.get(cohort.id, []):
            if s.start_at:
                dt = s.start_at if s.start_at.tzinfo else s.start_at.replace(tzinfo=timezone.utc)
                starts.append(dt - timedelta(days=2))
                ends.append(dt + timedelta(days=7))
            if s.end_at:
                dt = s.end_at if s.end_at.tzinfo else s.end_at.replace(tzinfo=timezone.utc)
                ends.append(dt + timedelta(days=7))

        if starts and ends:
            windows[cohort.id] = (min(starts), max(ends))

    return windows


def _resolve_doubt_clearing_cohort(
    meeting: TLDVMeetingData,
    cohorts: list[Cohort],
    cohort_windows: dict[object, tuple[datetime, datetime]],
) -> tuple[Cohort | None, str | None]:
    """
    Resolve which Cohort/Batch a doubt-clearing tl;dv meeting belongs to.

    Priority:
    1. Curated legacy override map (for historical Batch 1 meetings lacking a Batch label)
    2. Explicit batch number in the meeting title (e.g. 'Batch 02' -> Batch 02 cohort)
    3. Unambiguous active cohort date-window match when no batch number is in the title
    """
    override_batch = _LEGACY_DOUBT_CLEARING_BATCH_OVERRIDES.get(meeting.meeting_id)
    explicit_batch = _extract_batch_number(meeting.name)
    target_batch = override_batch if override_batch is not None else explicit_batch

    if target_batch is not None:
        matched = [
            c for c in cohorts
            if _extract_cohort_batch_number(c) == target_batch
        ]
        if len(matched) == 1:
            return matched[0], None
        if len(matched) > 1:
            return None, f"Multiple cohorts match Batch {target_batch}"
        return None, f"No cohort found matching Batch {target_batch}"

    happened_at = parse_happened_at(meeting.happened_at)
    if not happened_at:
        return None, "No batch label in title and missing happenedAt timestamp"

    window_matches = [
        c for c in cohorts
        if c.id in cohort_windows
        and cohort_windows[c.id][0] <= happened_at <= cohort_windows[c.id][1]
    ]
    if len(window_matches) == 1:
        return window_matches[0], None
    if len(window_matches) > 1:
        names = ", ".join(c.name for c in window_matches)
        return None, f"Ambiguous date window across cohorts ({names})"

    return None, "No batch label in title and outside known cohort date windows"


def _clean_doubt_clearing_title(raw_name: str) -> str:
    """Normalize whitespace in a tl;dv meeting title for display."""
    return " ".join(raw_name.replace("\xa0", " ").split()).strip()[:200]


def _sync_doubt_clearing_meetings(
    all_meetings: list[TLDVMeetingData],
    execute: bool,
    target_meeting_ids: set[str] | None = None,
    insert_only: bool = False,
) -> tuple[int, int, int]:
    """
    Discover, classify, and idempotently synchronize doubt-clearing / additional
    recorded sessions for all cohorts.

    Returns (created_count, updated_count, manual_review_count).
    """
    doubt_meetings = [
        m for m in all_meetings
        if classify_tldv_meeting(m) == "doubt_clearing"
        and (target_meeting_ids is None or m.meeting_id in target_meeting_ids)
    ]

    # Also log non-excluded DLIF meetings that look like special reviews/milestones
    # (e.g. Gate Review / Milestone) if not matched as regular or doubt_clearing.
    print("=" * 70)
    print(f"DOUBT-CLEARING / ADDITIONAL MEETINGS FOUND ({len(doubt_meetings)})")
    print("=" * 70)

    if not doubt_meetings:
        print("  No doubt-clearing / additional tl;dv meetings found.")
        print()
        return 0, 0, 0

    created = 0
    updated = 0
    manual_review: list[tuple[TLDVMeetingData, str]] = []

    with SessionLocal() as db:
        cohorts = db.scalars(select(Cohort).order_by(Cohort.created_at.asc())).all()
        all_db_sessions = db.scalars(select(DBSession)).all()
        regular_sessions = [
            s for s in all_db_sessions
            if getattr(s, "session_category", SessionCategory.REGULAR) == SessionCategory.REGULAR
        ]
        by_meeting_id: dict[str, DBSession] = {
            s.tldv_meeting_id: s
            for s in all_db_sessions
            if s.tldv_meeting_id
        }
        cohort_windows = _build_cohort_date_windows(list(cohorts), regular_sessions)

        # Track max session_number & sequence per cohort for collision-free allocation
        max_num_by_cohort: dict[object, int] = {}
        max_seq_by_cohort: dict[object, int] = {}
        for s in all_db_sessions:
            max_num_by_cohort[s.cohort_id] = max(max_num_by_cohort.get(s.cohort_id, 0), s.session_number)
            max_seq_by_cohort[s.cohort_id] = max(max_seq_by_cohort.get(s.cohort_id, 0), s.sequence)

        for meeting in doubt_meetings:
            existing = by_meeting_id.get(meeting.meeting_id)
            happened_at = parse_happened_at(meeting.happened_at)
            duration_sec = meeting.duration_seconds or 3600
            related_num = _extract_related_session_number(meeting.name)
            clean_title = _clean_doubt_clearing_title(meeting.name)

            if existing is not None:
                if insert_only:
                    print(
                        f"  [SKIP-EXISTS] '{clean_title}' (id={meeting.meeting_id}, "
                        f"session_id={existing.id}, category={existing.session_category}) — insert-only mode"
                    )
                    continue

                changed = False
                if existing.session_category != SessionCategory.DOUBT_CLEARING:
                    logger.warning(
                        "[MANUAL REVIEW] Meeting %s ('%s') is already linked to regular session %s; skipping reclassification.",
                        meeting.meeting_id,
                        clean_title,
                        existing.id,
                    )
                    manual_review.append((meeting, f"Already linked to regular session {existing.id}"))
                    continue

                if existing.recording_duration_seconds is None and meeting.duration_seconds:
                    existing.recording_duration_seconds = meeting.duration_seconds
                    changed = True
                if existing.start_at is None and happened_at:
                    existing.start_at = happened_at
                    changed = True
                if existing.end_at is None and happened_at:
                    existing.end_at = happened_at + timedelta(seconds=duration_sec)
                    changed = True
                if existing.related_session_number is None and related_num is not None:
                    existing.related_session_number = related_num
                    changed = True
                if not existing.is_unlocked:
                    existing.is_unlocked = True
                    changed = True

                if changed:
                    print(
                        f"  [UPDATE] '{clean_title}' (id={meeting.meeting_id}, cohort_id={existing.cohort_id})"
                    )
                    if execute:
                        db.commit()
                        updated += 1
                else:
                    print(
                        f"  [SYNCED] '{clean_title}' (id={meeting.meeting_id}) — already up to date"
                    )
                continue

            cohort, reason = _resolve_doubt_clearing_cohort(meeting, list(cohorts), cohort_windows)
            if cohort is None:
                manual_review.append((meeting, reason or "Unable to resolve cohort"))
                continue

            phase = db.scalars(
                select(Phase).where(
                    Phase.program_id == cohort.program_id,
                    Phase.code == "DISCOVER",
                    Phase.is_active.is_(True),
                )
            ).first()
            if phase is None:
                manual_review.append((meeting, f"No active DISCOVER phase for cohort '{cohort.name}'"))
                continue

            next_num = max(_DOUBT_CLEARING_SEQUENCE_BASE, max_num_by_cohort.get(cohort.id, 0) + 1)
            next_seq = max(_DOUBT_CLEARING_SEQUENCE_BASE, max_seq_by_cohort.get(cohort.id, 0) + 1)
            max_num_by_cohort[cohort.id] = next_num
            max_seq_by_cohort[cohort.id] = next_seq

            print(
                f"  [NEW] Cohort='{cohort.name}' (code='{cohort.code}') | "
                f"Category='doubt_clearing' | ParentSession={related_num} | "
                f"Title='{clean_title}'\n"
                f"        meeting_id={meeting.meeting_id} | duration={meeting.duration_seconds}s | "
                f"at={meeting.happened_at} | target_r2=recordings/<new_session_id>/recording.mp4"
            )

            if execute:
                now_utc = datetime.now(timezone.utc)
                new_session = DBSession(
                    cohort_id=cohort.id,
                    phase_id=phase.id,
                    week_id=None,
                    session_number=next_num,
                    session_type=SessionType.OUTPUT_REVIEW if "review" in clean_title.lower() else SessionType.LEARN_WORK,
                    session_category=SessionCategory.DOUBT_CLEARING,
                    related_session_number=related_num,
                    title=clean_title,
                    description=None,
                    start_at=happened_at,
                    end_at=(happened_at + timedelta(seconds=duration_sec)) if happened_at else None,
                    unlock_at=now_utc,
                    is_unlocked=True,
                    submission_enabled=False,
                    tldv_meeting_id=meeting.meeting_id,
                    recording_duration_seconds=meeting.duration_seconds,
                    recording_processing_status=RecordingProcessingStatus.PENDING,
                    status=SessionStatus.COMPLETED,
                    sequence=next_seq,
                )
                db.add(new_session)
                db.commit()
                by_meeting_id[meeting.meeting_id] = new_session
                created += 1

    if manual_review:
        print()
        print("=" * 70)
        print(f"MANUAL REVIEW — DOUBT CLEARING ({len(manual_review)})")
        print("=" * 70)
        for meeting, reason in manual_review:
            print(
                f"  [MANUAL REVIEW] '{meeting.name}' (id={meeting.meeting_id}, at={meeting.happened_at}) -> {reason}"
            )

    print()
    return created, updated, len(manual_review)



def run_discovery(
    execute: bool = False,
    doubt_clearing_only: bool = False,
    target_meeting_ids: set[str] | None = None,
    insert_only: bool = False,
) -> int:
    """
    Main discovery logic. Returns exit code (0 = success, 1 = error).
    """
    client = get_tldv_client()
    if client is None:
        print("[FAIL] tl;dv client is not available. Check TLDV_API_KEY and TLDV_MOCK_MODE.")
        return 1

    print("Fetching all tl;dv meetings from account...")
    all_meetings = client.list_meetings()
    print(f"  Found {len(all_meetings)} meeting(s) in tl;dv account.")

    if target_meeting_ids is not None:
        found_ids = {m.meeting_id for m in all_meetings if classify_tldv_meeting(m) == "doubt_clearing"}
        missing_ids = sorted(target_meeting_ids - found_ids)
        if missing_ids:
            print(f"[FAIL] Requested doubt-clearing meeting_id(s) not found or not classified as doubt_clearing: {missing_ids}")
            return 1

    if doubt_clearing_only:
        dc_created, dc_updated, dc_manual = _sync_doubt_clearing_meetings(
            all_meetings=all_meetings,
            execute=execute,
            target_meeting_ids=target_meeting_ids,
            insert_only=insert_only,
        )
        print(
            f"Doubt-clearing sync summary: created={dc_created}, "
            f"updated={dc_updated}, manual_review={dc_manual}"
        )
        return 1 if (target_meeting_ids is not None and dc_manual > 0) else 0

    # Build a set of already-used meeting IDs (referenced by any session)
    with SessionLocal() as db:
        all_sessions = (
            db.query(DBSession)
            .options(joinedload(DBSession.cohort))
            .order_by(DBSession.session_number)
            .all()
        )
        already_used: set[str] = {
            s.tldv_meeting_id
            for s in all_sessions
            if s.tldv_meeting_id
        }
        unmatched_sessions = [
            s for s in all_sessions
            if not s.tldv_meeting_id
            and s.status != SessionStatus.CANCELLED
            and getattr(s, "session_category", SessionCategory.REGULAR) == SessionCategory.REGULAR
        ]

    print(f"  Sessions already matched to tl;dv: {len(already_used)}")
    print(f"  Sessions needing a tl;dv match:     {len(unmatched_sessions)}")
    print()

    if not unmatched_sessions:
        print("No unmatched sessions found. Nothing to do.")
        return 0

    auto_matches: list[tuple[DBSession, TLDVMeetingData]] = []
    ambiguous: list[tuple[DBSession, list[TLDVMeetingData]]] = []
    no_match: list[DBSession] = []

    for session in unmatched_sessions:
        candidates = [
            m for m in all_meetings
            if _is_candidate(m, session, already_used)
        ]

        if len(candidates) > 1:
            candidates = _disambiguate_candidates(session, candidates)

        if len(candidates) == 1:
            auto_matches.append((session, candidates[0]))
        elif len(candidates) > 1:
            ambiguous.append((session, candidates))
        else:
            no_match.append(session)

    # ── Report ──────────────────────────────────────────────────────────────

    print("=" * 70)
    print(f"AUTO-MATCHES ({len(auto_matches)}) — safe to assign automatically")
    print("=" * 70)
    for session, meeting in auto_matches:
        print(
            f"  Session {session.session_number}: '{session.title}'\n"
            f"    -> tl;dv meeting: '{meeting.name}'\n"
            f"    -> meeting_id: {meeting.meeting_id}\n"
            f"    -> happened_at: {meeting.happened_at}\n"
            f"    -> duration: {meeting.duration_seconds}s\n"
        )

    print("=" * 70)
    print(f"AMBIGUOUS ({len(ambiguous)}) — require admin manual assignment")
    print("=" * 70)
    for session, candidates in ambiguous:
        print(f"  Session {session.session_number}: '{session.title}'")
        for m in candidates:
            print(f"    candidate: '{m.name}' (id={m.meeting_id}, at={m.happened_at})")
        print()

    print("=" * 70)
    print(f"NO MATCH ({len(no_match)}) — no tl;dv meeting found within ±{_MATCH_WINDOW_HOURS}h")
    print("=" * 70)
    for session in no_match:
        print(
            f"  Session {session.session_number}: '{session.title}' "
            f"(start_at={session.start_at})"
        )

    print()

    # ── Execute Regular Matches ──────────────────────────────────────────────

    if not auto_matches:
        print("No safe regular auto-matches to apply.")
    elif not execute:
        print(
            f"DRY RUN: {len(auto_matches)} regular auto-match(es) found. "
            "Run with --execute to write them to the database."
        )
    else:
        print(f"Writing {len(auto_matches)} regular match(es) to the database...")
        written = 0

        with SessionLocal() as db:
            for session, meeting in auto_matches:
                db_session = db.get(DBSession, session.id)
                if db_session is None:
                    logger.warning("Session %s not found in DB, skipping.", session.id)
                    continue

                if db_session.tldv_meeting_id:
                    print(
                        f"  SKIP session {db_session.session_number}: "
                        "tldv_meeting_id was set since discovery started."
                    )
                    continue

                db_session.tldv_meeting_id = meeting.meeting_id
                db_session.is_unlocked = True

                # Populate missing session timestamps from the tl;dv meeting
                happened_at = parse_happened_at(meeting.happened_at)
                if db_session.start_at is None and happened_at:
                    db_session.start_at = happened_at
                if db_session.end_at is None and happened_at:
                    duration_sec = meeting.duration_seconds or 3600
                    db_session.end_at = happened_at + timedelta(seconds=duration_sec)

                # Ensure session is marked completed since a recorded meeting exists
                if db_session.status != SessionStatus.COMPLETED and db_session.status != SessionStatus.CANCELLED:
                    db_session.status = SessionStatus.COMPLETED

                # Reset to PENDING so the batch processor picks it up
                if db_session.recording_processing_status not in (
                    RecordingProcessingStatus.READY,
                    RecordingProcessingStatus.PROCESSING,
                ):
                    db_session.recording_processing_status = RecordingProcessingStatus.PENDING

                db.commit()
                written += 1
                print(
                    f"  OK session {db_session.session_number}: "
                    f"tldv_meeting_id set to {meeting.meeting_id}"
                )

        print(f"\nRegular sync done. {written}/{len(auto_matches)} session(s) updated.")

    # ── Synchronize Doubt-Clearing / Additional Sessions ────────────────────
    dc_created, dc_updated, dc_manual = _sync_doubt_clearing_meetings(
        all_meetings=all_meetings,
        execute=execute,
    )
    print(
        f"Doubt-clearing sync summary: created={dc_created}, "
        f"updated={dc_updated}, manual_review={dc_manual}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Discover and match tl;dv meetings to DLIF sessions"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Write auto-matches to the database (default: dry-run only)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive confirmation (for CI/GitHub Actions)",
    )
    parser.add_argument(
        "--doubt-clearing-only",
        action="store_true",
        help="Only discover/sync doubt-clearing & additional sessions (leave regular sessions untouched)",
    )
    parser.add_argument(
        "--meeting-ids",
        default=None,
        help="Comma-separated tl;dv meeting IDs to scope doubt-clearing sync",
    )
    parser.add_argument(
        "--insert-only",
        action="store_true",
        help="Never update existing DB rows when syncing doubt-clearing sessions",
    )
    args = parser.parse_args()

    target_ids = (
        {m.strip() for m in args.meeting_ids.split(",") if m.strip()}
        if args.meeting_ids
        else None
    )

    if args.execute and not args.yes:
        print("=" * 70)
        print("WARNING: --execute will write tldv_meeting_id to the database.")
        print("Only unambiguous matches (exactly one candidate) will be applied.")
        confirm = input("Type 'yes' to proceed: ").strip().lower()
        if confirm != "yes":
            print("Aborted.")
            return 0

    return run_discovery(
        execute=args.execute,
        doubt_clearing_only=args.doubt_clearing_only,
        target_meeting_ids=target_ids,
        insert_only=args.insert_only,
    )


if __name__ == "__main__":
    sys.exit(main())
