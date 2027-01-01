"""Long-term memory for JARVIS: SQLite tables of facts and proactive reminders.

The database lives at `data/memory.db` by default (relative to the working directory, or under
`DATA_DIR` when set). Override the exact file with the `MEMORY_DB_PATH` environment variable or
by passing `db_path=` to any helper. Everything here is plain stdlib sqlite3 and thread-safe.

Three tables share the file:
    memories     durable facts about the caller
    reminders    pending/completed reminder messages with a trigger time in Pakistan time (PKT)
    seen_emails  every email Message-ID already triaged/announced, so mail is handled exactly once
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import DEFAULT_OWNER_NAME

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
    created_at TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'call'
)
"""

SEEN_EMAILS_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_emails (
    message_id TEXT PRIMARY KEY,
    mailbox TEXT NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    email_date TEXT NOT NULL DEFAULT '',
    important INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    processed_at TEXT NOT NULL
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
    # Existing databases predate the delivery channel column; add it in place, defaulting to "call".
    reminder_columns = {row[1] for row in conn.execute("PRAGMA table_info(reminders)")}
    if "channel" not in reminder_columns:
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN channel TEXT NOT NULL DEFAULT 'call'")
        except sqlite3.OperationalError as exc:  # another connection may have migrated it first
            if "duplicate column" not in str(exc).lower():
                raise
    conn.execute(SEEN_EMAILS_SCHEMA)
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
LEGACY_NAME_FRAGMENT = "Rilman"  # legacy garbled name removed during the one-time repair


def canonical_name_fact(owner_name: str | None = None) -> str:
    """Return the replacement memory fact using OWNER_NAME (or the generic "Owner" default)."""
    raw = os.getenv("OWNER_NAME", "") if owner_name is None else owner_name
    name = " ".join(str(raw or "").split()) or DEFAULT_OWNER_NAME
    return f"The user's name is {name}."


CANONICAL_NAME_FACT = canonical_name_fact()


def replace_legacy_name_memories(
    old_fragment: str = LEGACY_NAME_FRAGMENT,
    new_fact: str | None = None,
    *,
    db_path: str | os.PathLike[str] | None = None,
    owner_name: str | None = None,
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
    replacement = _clean(new_fact if new_fact is not None else canonical_name_fact(owner_name))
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


REMINDER_CHANNELS = ("call", "dm")


def normalize_reminder_channel(channel: object) -> str:
    """Return "dm" or "call"; anything unset or unrecognised falls back to "call"."""
    value = str(channel or "").strip().lower()
    return value if value in REMINDER_CHANNELS else "call"


def _reminder_row(row: sqlite3.Row) -> dict:
    return {
        "id": int(row["id"]),
        "message": row["message"],
        "trigger_at_iso": row["trigger_at_iso"],
        "channel": normalize_reminder_channel(row["channel"] if "channel" in row.keys() else "call"),
        "created_at": row["created_at"],
    }


def save_reminder(
    message: str,
    trigger_at_iso: str,
    *,
    channel: str = "call",
    db_path: str | os.PathLike[str] | None = None,
) -> int | None:
    """Store a pending reminder and return its row id. Blank input or a bad timestamp returns None.

    The trigger time is normalised to Pakistan time (Asia/Karachi) with an explicit +05:00 offset so
    reminders sort and compare consistently; a value without an offset is taken as PKT. The delivery
    channel is "call" (default) or "dm"; anything else falls back to "call".
    """
    text = _clean_reminder(message)
    moment = _parse_iso(trigger_at_iso)
    if not text or moment is None:
        return None
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _write_lock, closing(_connect(_resolve(db_path))) as conn:
        cursor = conn.execute(
            "INSERT INTO reminders (message, trigger_at_iso, done, created_at, channel) VALUES (?, ?, 0, ?, ?)",
            (text, moment.isoformat(timespec="seconds"), created_at, normalize_reminder_channel(channel)),
        )
        conn.commit()
        return int(cursor.lastrowid) if cursor.lastrowid is not None else None


def list_pending_reminders(*, db_path: str | os.PathLike[str] | None = None) -> list[dict]:
    """Return every pending reminder as {id, message, trigger_at_iso, channel, created_at}, soonest first."""
    with closing(_connect(_resolve(db_path))) as conn:
        rows = conn.execute(
            "SELECT id, message, trigger_at_iso, channel, created_at FROM reminders "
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


# --------------------------------------------------------------------------- email tracking
MAX_EMAIL_ID_CHARS = 250
MAX_EMAIL_FIELD_CHARS = 200
MAX_EMAIL_SUMMARY_CHARS = 400


def _clean_email_id(message_id: object) -> str:
    text = " ".join(str(message_id or "").split())
    return text[:MAX_EMAIL_ID_CHARS]


def _clean_email_field(value: object, limit: int = MAX_EMAIL_FIELD_CHARS) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def get_seen_email(
    message_id: object, *, db_path: str | os.PathLike[str] | None = None
) -> dict | None:
    """Return the stored triage row for a Message-ID, or None if it has never been processed."""
    key = _clean_email_id(message_id)
    if not key:
        return None
    with closing(_connect(_resolve(db_path))) as conn:
        row = conn.execute(
            "SELECT message_id, mailbox, sender, subject, email_date, important, summary, processed_at "
            "FROM seen_emails WHERE message_id = ?",
            (key,),
        ).fetchone()
    if row is None:
        return None
    return _seen_email_row(row)


def is_email_seen(message_id: object, *, db_path: str | os.PathLike[str] | None = None) -> bool:
    """True when this Message-ID is already in seen_emails."""
    return get_seen_email(message_id, db_path=db_path) is not None


def mark_email_seen(
    message_id: object,
    *,
    mailbox: str = "",
    sender: str = "",
    subject: str = "",
    email_date: str = "",
    important: bool = False,
    summary: str = "",
    db_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Record a processed Message-ID with its triage result. Returns True only for a new row.

    Recording is first-write-wins: a Message-ID that is already stored is left untouched (and
    False is returned), so overlapping watcher ticks or a call-time check_emails can never
    re-triage or announce the same email twice.
    """
    key = _clean_email_id(message_id)
    if not key:
        return False
    processed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _write_lock, closing(_connect(_resolve(db_path))) as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO seen_emails "
            "(message_id, mailbox, sender, subject, email_date, important, summary, processed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                _clean_email_field(mailbox),
                _clean_email_field(sender),
                _clean_email_field(subject),
                _clean_email_field(email_date),
                1 if important else 0,
                _clean_email_field(summary, MAX_EMAIL_SUMMARY_CHARS),
                processed_at,
            ),
        )
        conn.commit()
        return int(cursor.rowcount or 0) > 0


def _seen_email_row(row: sqlite3.Row) -> dict:
    return {
        "message_id": row["message_id"],
        "mailbox": row["mailbox"],
        "sender": row["sender"],
        "subject": row["subject"],
        "date": row["email_date"],
        "important": bool(row["important"]),
        "summary": row["summary"],
        "processed_at": row["processed_at"],
    }
