"""Long-term memory for JARVIS: SQLite tables of facts and proactive reminders.

The database lives at `data/memory.db` by default (relative to the working directory, or under
`DATA_DIR` when set). Override the exact file with the `MEMORY_DB_PATH` environment variable or
by passing `db_path=` to any helper. Everything here is plain stdlib sqlite3 and thread-safe.

Two tables share the file:
    memories   durable facts about the caller
    reminders  pending/completed reminder messages with a trigger time in Pakistan time (PKT)
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_DB_NAME = "memory.db"
DEFAULT_LIST_LIMIT = 20
MAX_LIST_LIMIT = 100
MAX_FACT_CHARS = 500
MAX_REMINDER_CHARS = 500

# Asia/Karachi (PKT) is a fixed UTC+5 offset with no daylight saving, so no tzdata is needed.
PKT = timezone(timedelta(hours=5), "PKT")

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    fact TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

REMINDERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message TEXT NOT NULL,
    trigger_at_iso TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
)
"""

# SQLite allows one writer at a time; serialise our short writes across worker threads.
_write_lock = threading.Lock()


# --------------------------------------------------------------------------- paths and plumbing
def default_db_path() -> Path:
    """`MEMORY_DB_PATH` if set, otherwise `<DATA_DIR or data>/memory.db`."""
    override = os.environ.get("MEMORY_DB_PATH", "").strip()
    if override:
        return Path(override)
    data_dir = os.environ.get("DATA_DIR", "").strip() or "data"
    return Path(data_dir) / DEFAULT_DB_NAME


def _resolve(db_path: str | os.PathLike[str] | None) -> Path:
    return Path(db_path) if db_path is not None else default_db_path()


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)  # auto-create data/ when missing
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    conn.execute(REMINDERS_SCHEMA)
    return conn


def _clean(fact: object) -> str:
    text = " ".join(str(fact or "").split())
    if len(text) > MAX_FACT_CHARS:
        text = text[: MAX_FACT_CHARS - 3].rstrip() + "..."
    return text


def _like_pattern(keyword: str) -> str:
    escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# --------------------------------------------------------------------------- public helpers
def save_memory(fact: str, *, db_path: str | os.PathLike[str] | None = None) -> int | None:
    """Store a fact and return its row id. Blank facts return None; duplicates are not repeated."""
    text = _clean(fact)
    if not text:
        return None
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _write_lock, closing(_connect(_resolve(db_path))) as conn:
        existing = conn.execute(
            "SELECT id FROM memories WHERE fact = ? COLLATE NOCASE ORDER BY id LIMIT 1", (text,)
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
        cursor = conn.execute("INSERT INTO memories (fact, created_at) VALUES (?, ?)", (text, created_at))
        conn.commit()
        return int(cursor.lastrowid) if cursor.lastrowid is not None else None


def list_memories(limit: int = DEFAULT_LIST_LIMIT, *, db_path: str | os.PathLike[str] | None = None) -> list[dict]:
    """Return up to `limit` stored memories as `{id, fact, created_at}`, oldest of those first."""
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = DEFAULT_LIST_LIMIT
    count = max(1, min(count, MAX_LIST_LIMIT))
    with closing(_connect(_resolve(db_path))) as conn:
        rows = conn.execute(
            "SELECT id, fact, created_at FROM ("
            "  SELECT id, fact, created_at FROM memories ORDER BY id DESC LIMIT ?"
            ") ORDER BY id ASC",
            (count,),
        ).fetchall()
    return [{"id": int(row["id"]), "fact": row["fact"], "created_at": row["created_at"]} for row in rows]


def delete_memory(keyword_or_id: str | int, *, db_path: str | os.PathLike[str] | None = None) -> int:
    """Delete a memory by numeric id (e.g. 3 or "#3") or every fact containing the keyword.

    Returns the number of rows removed.
    """
    raw = str(keyword_or_id if keyword_or_id is not None else "").strip()
    if not raw:
        return 0
    with _write_lock, closing(_connect(_resolve(db_path))) as conn:
        candidate = raw.lstrip("#").strip()
        if candidate.isdigit():
            cursor = conn.execute("DELETE FROM memories WHERE id = ?", (int(candidate),))
        else:
            cursor = conn.execute(
                "DELETE FROM memories WHERE fact LIKE ? ESCAPE '\\'", (_like_pattern(raw),)
            )
        conn.commit()
        return int(cursor.rowcount or 0)


def format_memories_for_prompt(
    limit: int = DEFAULT_LIST_LIMIT, *, db_path: str | os.PathLike[str] | None = None
) -> str:
    """Render stored memories as a short system-prompt section, or "" when there are none."""
    rows = list_memories(limit, db_path=db_path)
    if not rows:
        return ""
    lines = [f"- {row['fact']}" for row in rows]
    return (
        "THINGS YOU REMEMBER ABOUT THE CALLER FROM PREVIOUS CALLS\n"
        + "\n".join(lines)
        + "\nUse these naturally only when relevant; never recite the list."
    )


# --------------------------------------------------------------------------- startup cleanup
LEGACY_NAME_FRAGMENT = "Rilman"  # how Whisper used to mishear the caller's name
CANONICAL_NAME_FACT = "The user's name is spelled Ghilman and pronounced Ghilmaan."


def replace_legacy_name_memories(
    old_fragment: str = LEGACY_NAME_FRAGMENT,
    new_fact: str = CANONICAL_NAME_FACT,
    *,
    db_path: str | os.PathLike[str] | None = None,
) -> int:
    """One-time startup repair: replace any fact containing "Rilman" (case-insensitive).

    Every matching row is removed and a single canonical name fact is stored in its place (unless
    an identical fact is already there). A missing database is left alone. Returns the number of
    legacy rows removed, so callers can log only when something actually changed.
    """
    path = _resolve(db_path)
    if not path.exists():
        return 0  # nothing stored yet: do not create a database just to check
    needle = " ".join(str(old_fragment or "").split())
    replacement = _clean(new_fact)
    if not needle or not replacement:
        return 0
    pattern = _like_pattern(needle)
    with _write_lock, closing(_connect(path)) as conn:
        rows = conn.execute("SELECT id FROM memories WHERE fact LIKE ? ESCAPE '\\'", (pattern,)).fetchall()
        if not rows:
            return 0
        conn.execute("DELETE FROM memories WHERE fact LIKE ? ESCAPE '\\'", (pattern,))
        existing = conn.execute(
            "SELECT id FROM memories WHERE fact = ? COLLATE NOCASE LIMIT 1", (replacement,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO memories (fact, created_at) VALUES (?, ?)",
                (replacement, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        conn.commit()
        return len(rows)


# --------------------------------------------------------------------------- reminders
def _parse_iso(value: object) -> datetime | None:
    """Parse an ISO 8601 timestamp as Pakistan time. Naive values are taken as PKT."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=PKT)
    return moment.astimezone(PKT)


def _clean_reminder(message: object) -> str:
    text = " ".join(str(message or "").split())
    if len(text) > MAX_REMINDER_CHARS:
        text = text[: MAX_REMINDER_CHARS - 3].rstrip() + "..."
    return text


def _reminder_row(row: sqlite3.Row) -> dict:
    return {
        "id": int(row["id"]),
        "message": row["message"],
        "trigger_at_iso": row["trigger_at_iso"],
        "created_at": row["created_at"],
    }


def save_reminder(
    message: str, trigger_at_iso: str, *, db_path: str | os.PathLike[str] | None = None
) -> int | None:
    """Store a pending reminder and return its row id. Blank input or a bad timestamp returns None.

    The trigger time is normalised to Pakistan time (Asia/Karachi) with an explicit +05:00 offset so
    reminders sort and compare consistently; a value without an offset is taken as PKT.
    """
    text = _clean_reminder(message)
    moment = _parse_iso(trigger_at_iso)
    if not text or moment is None:
        return None
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _write_lock, closing(_connect(_resolve(db_path))) as conn:
        cursor = conn.execute(
            "INSERT INTO reminders (message, trigger_at_iso, done, created_at) VALUES (?, ?, 0, ?)",
            (text, moment.isoformat(timespec="seconds"), created_at),
        )
        conn.commit()
        return int(cursor.lastrowid) if cursor.lastrowid is not None else None


def list_pending_reminders(*, db_path: str | os.PathLike[str] | None = None) -> list[dict]:
    """Return every reminder not yet delivered as {id, message, trigger_at_iso, created_at}, soonest first."""
    with closing(_connect(_resolve(db_path))) as conn:
        rows = conn.execute(
            "SELECT id, message, trigger_at_iso, created_at FROM reminders "
            "WHERE done = 0 ORDER BY trigger_at_iso ASC, id ASC"
        ).fetchall()
    return [_reminder_row(row) for row in rows]


def get_due_reminders(now_iso: str, *, db_path: str | os.PathLike[str] | None = None) -> list[dict]:
    """Return pending reminders whose trigger time is at or before now_iso, soonest first.

    now_iso is an ISO 8601 timestamp (naive means PKT; other offsets are converted). An unreadable
    now_iso returns [] so a bad clock value can never fire everything at once.
    """
    now = _parse_iso(now_iso)
    if now is None:
        return []
    due: list[tuple[datetime, dict]] = []
    for row in list_pending_reminders(db_path=db_path):
        moment = _parse_iso(row["trigger_at_iso"])
        if moment is not None and moment <= now:
            due.append((moment, row))
    due.sort(key=lambda item: (item[0], item[1]["id"]))
    return [row for _, row in due]


def mark_reminder_done(reminder_id: int, *, db_path: str | os.PathLike[str] | None = None) -> bool:
    """Mark a pending reminder as delivered. Returns True only if it was pending and is now done."""
    rid = _as_id(reminder_id)
    if rid is None:
        return False
    with _write_lock, closing(_connect(_resolve(db_path))) as conn:
        cursor = conn.execute("UPDATE reminders SET done = 1 WHERE id = ? AND done = 0", (rid,))
        conn.commit()
        return int(cursor.rowcount or 0) > 0


def delete_reminder(reminder_id: int, *, db_path: str | os.PathLike[str] | None = None) -> bool:
    """Delete a reminder row by id. Returns True if a row was removed."""
    rid = _as_id(reminder_id)
    if rid is None:
        return False
    with _write_lock, closing(_connect(_resolve(db_path))) as conn:
        cursor = conn.execute("DELETE FROM reminders WHERE id = ?", (rid,))
        conn.commit()
        return int(cursor.rowcount or 0) > 0


def _as_id(value: object) -> int | None:
    text = str(value if value is not None else "").strip().lstrip("#")
    if not text.isdigit():
        return None
    number = int(text)
    return number if number > 0 else None
