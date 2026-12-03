"""Work activity log (``work_activity.db``): what changed, who did it, when.

Writes never break the action they record: a failing DB only warns.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from openjarvis.core.paths import get_config_dir
from openjarvis.work.policy import work_mode

logger = logging.getLogger(__name__)
MAX_TEXT = 300
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS activity (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "at TEXT, who TEXT CHECK(who IN ('user','assistant','system')), kind TEXT, "
    "text TEXT)"
)


def db_path() -> Path:
    return get_config_dir() / "work_activity.db"


def _connect() -> sqlite3.Connection:
    """Open the DB, created and kept owner-only (0600); refuses symlinks."""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise PermissionError(f"refusing work activity db {path}: not yours")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    # ponytail: one connection per call; pool if it ever shows in profiles.
    conn = sqlite3.connect(path, timeout=1)
    conn.execute(_SCHEMA)
    return conn


def log(who: Literal["user", "assistant", "system"], kind: str, text: str) -> None:
    """Record one line (work mode only). Never raises a DB or file error."""
    if not work_mode():  # WorkModeError propagates: fail closed
        return
    try:
        conn = _connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO activity (at, who, kind, text) VALUES (?, ?, ?, ?)",
                    (
                        datetime.now(timezone.utc).isoformat(),
                        who,
                        kind,
                        str(text)[:MAX_TEXT],
                    ),
                )
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("work activity not recorded: %s", exc)


def recent(limit: int = 50) -> list[dict]:
    """Newest first. A broken DB reads as empty (with a warning)."""
    try:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT id, at, who, kind, text FROM activity ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("work activity unreadable: %s", exc)
        return []
    return [dict(zip(("id", "at", "who", "kind", "text"), r)) for r in rows]
