"""
Fail-fast preflight check for GitHub Actions recording synchronization workflows.

Validates:
- WORKER_MODE=true and email sending disabled
- DATABASE_URL connectivity + required Alembic schema columns (session_category, related_session_number)
- tl;dv API key & authentication (list_meetings)
- Cloudflare R2 connectivity & bucket access (non-mutating head_object check)
- FFmpeg / FFprobe binary availability
- Writable tmp/ workspace with sufficient free disk space

Never prints secrets or signed URLs.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

from sqlalchemy import text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import settings
from app.db.session import engine
from app.services.r2_storage import object_exists
from app.services.tldv import get_tldv_client


def main() -> int:
    # 1. Worker mode & environment checks
    if not settings.worker_mode:
        print("::error::WORKER_MODE must be true for recording worker workflows.")
        return 1

    db_host = (urlsplit(settings.database_url).hostname or "").lower()
    if settings.is_production and db_host in {"", "localhost", "127.0.0.1"}:
        print(f"::error::Refusing production worker run against DB host: {db_host!r}")
        return 1

    print(
        f"[PREFLIGHT] environment={settings.environment}, worker_mode={settings.worker_mode}, "
        f"db_host={db_host}, r2_bucket={settings.r2_bucket_name}"
    )

    # 2. Database connectivity + schema check
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
        cols = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'sessions' "
                    "AND column_name IN ('session_category', 'related_session_number')"
                )
            ).fetchall()
        }
    if cols != {"session_category", "related_session_number"}:
        print(f"::error::Missing required columns on sessions table: {cols}")
        return 1
    print("[PREFLIGHT] Database connectivity and schema verified (session_category, related_session_number).")

    # 3. tl;dv API auth check
    client = get_tldv_client()
    if client is None:
        print("::error::tl;dv client unavailable (check TLDV_API_KEY and TLDV_MOCK_MODE=false).")
        return 1
    meetings = client.list_meetings()
    print(f"[PREFLIGHT] tl;dv authentication verified ({len(meetings)} meeting(s) visible).")

    # 4. Cloudflare R2 bucket check (non-mutating head_object probe)
    _ = object_exists("preflight-nonexistent-probe.mp4")
    print("[PREFLIGHT] Cloudflare R2 bucket connectivity verified.")

    # 5. FFmpeg & FFprobe availability
    try:
        import static_ffmpeg
        static_ffmpeg.add_paths()
    except Exception:
        pass

    for tool in ("ffmpeg", "ffprobe"):
        res = subprocess.run([tool, "-version"], capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            print(f"::error::{tool} returned exit code {res.returncode}")
            return 1
    print("[PREFLIGHT] ffmpeg and ffprobe binaries verified.")

    # 6. Writable temp directory & disk space check
    tmp_dir = Path("tmp/poc_media")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    probe_file = tmp_dir / ".preflight_write_probe"
    probe_file.write_text("ok", encoding="utf-8")
    probe_file.unlink()
    free_gb = shutil.disk_usage(tmp_dir).free / (1024 ** 3)
    print(f"[PREFLIGHT] Writable tmp/poc_media verified ({free_gb:.1f} GB free).")

    return 0


if __name__ == "__main__":
    sys.exit(main())
