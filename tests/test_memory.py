from __future__ import annotations

import sqlite3
from datetime import datetime

from app import memory


def db(tmp_path):
    return tmp_path / "memory.db"


def test_default_path_is_data_memory_db_and_folder_is_auto_created(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
    monkeypatch.delenv("DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)

    memory_id = memory.save_memory("The caller's dog is called Max.")

    expected = tmp_path / "data" / "memory.db"
    assert memory_id == 1
    assert expected.is_file()
    with sqlite3.connect(expected) as conn:
        columns = [(row[1], row[2], row[5]) for row in conn.execute("PRAGMA table_info(memories)")]
        rows = conn.execute("SELECT id, fact, created_at FROM memories").fetchall()
    assert columns == [("id", "INTEGER", 1), ("fact", "TEXT", 0), ("created_at", "TEXT", 0)]
    assert rows[0][0] == 1 and rows[0][1] == "The caller's dog is called Max."
    datetime.fromisoformat(rows[0][2])  # created_at is a valid ISO timestamp


def test_memory_db_path_env_and_data_dir_are_respected(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "custom" / "facts.db"))
    memory.save_memory("Explicit override fact.")
    assert (tmp_path / "custom" / "facts.db").is_file()
    assert memory.list_memories()[0]["fact"] == "Explicit override fact."

    monkeypatch.delenv("MEMORY_DB_PATH")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "appdata"))
    memory.save_memory("Data dir fact.")
    assert (tmp_path / "appdata" / "memory.db").is_file()
    assert [row["fact"] for row in memory.list_memories()] == ["Data dir fact."]


def test_save_memory_trims_blank_input_and_deduplicates(tmp_path):
    path = db(tmp_path)
    assert memory.save_memory("   ", db_path=path) is None
    assert memory.save_memory(None, db_path=path) is None
    assert not path.exists()  # blank input never touches the database
    assert memory.list_memories(db_path=path) == []

    first = memory.save_memory("  The caller   prefers tea over coffee.  ", db_path=path)
    again = memory.save_memory("the caller prefers TEA over coffee.", db_path=path)
    assert first == again == 1
    rows = memory.list_memories(db_path=path)
    assert len(rows) == 1
    assert rows[0]["fact"] == "The caller prefers tea over coffee."


def test_long_facts_are_capped(tmp_path):
    path = db(tmp_path)
    memory.save_memory("x" * 900, db_path=path)
    fact = memory.list_memories(db_path=path)[0]["fact"]
    assert len(fact) == memory.MAX_FACT_CHARS
    assert fact.endswith("...")


def test_list_memories_returns_newest_limit_in_chronological_order(tmp_path):
    path = db(tmp_path)
    for index in range(1, 26):
        memory.save_memory(f"Fact number {index}.", db_path=path)

    default_rows = memory.list_memories(db_path=path)
    assert len(default_rows) == 20
    assert default_rows[0]["fact"] == "Fact number 6."
    assert default_rows[-1]["fact"] == "Fact number 25."
    assert [row["id"] for row in default_rows] == list(range(6, 26))

    assert [row["fact"] for row in memory.list_memories(3, db_path=path)] == [
        "Fact number 23.", "Fact number 24.", "Fact number 25.",
    ]
    assert len(memory.list_memories(1000, db_path=path)) == 25  # clamped, never more than exists


def test_delete_memory_by_id_keyword_and_misses(tmp_path):
    path = db(tmp_path)
    first = memory.save_memory("The caller lives in Lahore.", db_path=path)
    memory.save_memory("The caller's birthday is in March.", db_path=path)
    memory.save_memory("The caller likes mangoes.", db_path=path)

    assert memory.delete_memory("  ", db_path=path) == 0
    assert memory.delete_memory("nonexistent", db_path=path) == 0
    assert memory.delete_memory(999, db_path=path) == 0

    assert memory.delete_memory("MANGOES", db_path=path) == 1  # case-insensitive keyword
    assert memory.delete_memory(f"#{first}", db_path=path) == 1  # id with hash
    assert [row["fact"] for row in memory.list_memories(db_path=path)] == [
        "The caller's birthday is in March."
    ]
    second = memory.list_memories(db_path=path)[0]["id"]
    assert memory.delete_memory(second, db_path=path) == 1
    assert memory.delete_memory(second, db_path=path) == 0  # already gone


def test_delete_memory_escapes_like_wildcards(tmp_path):
    path = db(tmp_path)
    memory.save_memory("The caller got 50% off at the shop.", db_path=path)
    memory.save_memory("The caller enjoys plain facts.", db_path=path)
    memory.save_memory("The caller uses snake_case names.", db_path=path)

    assert memory.delete_memory("%", db_path=path) == 1  # only the literal percent fact, not everything
    assert memory.delete_memory("_", db_path=path) == 1  # only the literal underscore fact
    assert [row["fact"] for row in memory.list_memories(db_path=path)] == [
        "The caller enjoys plain facts."
    ]


def test_format_memories_for_prompt(tmp_path):
    path = db(tmp_path)
    assert memory.format_memories_for_prompt(db_path=path) == ""

    memory.save_memory("The caller's favourite tea is cardamom chai.", db_path=path)
    memory.save_memory("The caller works night shifts on weekdays.", db_path=path)
    text = memory.format_memories_for_prompt(db_path=path)
    assert text.startswith("THINGS YOU REMEMBER ABOUT THE CALLER FROM PREVIOUS CALLS\n")
    assert "- The caller's favourite tea is cardamom chai." in text
    assert "- The caller works night shifts on weekdays." in text
    assert "never recite the list" in text
    assert text.index("cardamom") < text.index("night shifts")

    only_one = memory.format_memories_for_prompt(1, db_path=path)
    assert "night shifts" in only_one and "cardamom" not in only_one


def test_memories_persist_across_connections(tmp_path):
    path = db(tmp_path)
    memory.save_memory("Persisted fact.", db_path=path)
    assert [row["fact"] for row in memory.list_memories(db_path=path)] == ["Persisted fact."]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1


# --------------------------------------------------------------------------- startup cleanup
def test_replace_legacy_name_memory_replaces_rilman_fact(tmp_path):
    path = db(tmp_path)
    memory.save_memory("The caller's name is Rilman.", db_path=path)
    memory.save_memory("The caller likes mangoes.", db_path=path)

    assert memory.replace_legacy_name_memories(db_path=path) == 1
    facts = [row["fact"] for row in memory.list_memories(db_path=path)]
    assert facts == [
        "The caller likes mangoes.",
        "The user's name is Owner.",
    ]
    assert memory.CANONICAL_NAME_FACT == "The user's name is Owner."
    assert memory.format_memories_for_prompt(db_path=path).count("Rilman") == 0


def test_replace_legacy_name_memory_is_case_insensitive_and_collapses_duplicates(tmp_path):
    path = db(tmp_path)
    memory.save_memory("Caller: rilman", db_path=path)
    memory.save_memory("My name is RILMAN, not Vilma.", db_path=path)
    memory.save_memory("The caller's birthday is in March.", db_path=path)

    assert memory.replace_legacy_name_memories(db_path=path) == 2
    facts = [row["fact"] for row in memory.list_memories(db_path=path)]
    assert facts == [
        "The caller's birthday is in March.",
        memory.CANONICAL_NAME_FACT,
    ]
    # Running again is a no-op: the canonical fact is not duplicated.
    assert memory.replace_legacy_name_memories(db_path=path) == 0
    assert [row["fact"] for row in memory.list_memories(db_path=path)] == facts


def test_replace_legacy_name_memory_keeps_existing_canonical_fact(tmp_path):
    path = db(tmp_path)
    memory.save_memory(memory.CANONICAL_NAME_FACT, db_path=path)
    memory.save_memory("Rilman works night shifts.", db_path=path)

    assert memory.replace_legacy_name_memories(db_path=path) == 1
    assert [row["fact"] for row in memory.list_memories(db_path=path)] == [memory.CANONICAL_NAME_FACT]


def test_replace_legacy_name_memory_noop_cases(tmp_path, monkeypatch):
    path = tmp_path / "missing" / "memory.db"
    assert memory.replace_legacy_name_memories(db_path=path) == 0
    assert not path.exists()  # a fresh install is not given a database just for the check

    clean = db(tmp_path)
    memory.save_memory("Nothing to fix here.", db_path=clean)
    assert memory.replace_legacy_name_memories(db_path=clean) == 0
    assert [row["fact"] for row in memory.list_memories(db_path=clean)] == ["Nothing to fix here."]

    # Also works through the configured default path (MEMORY_DB_PATH).
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "env.db"))
    memory.save_memory("Old note: Rilman called.", db_path=tmp_path / "env.db")
    assert memory.replace_legacy_name_memories() == 1
    assert [row["fact"] for row in memory.list_memories()] == [memory.CANONICAL_NAME_FACT]


def test_canonical_name_fact_uses_owner_name(tmp_path, monkeypatch):
    assert memory.canonical_name_fact("  Ada   Lovelace ") == "The user's name is Ada Lovelace."
    assert memory.canonical_name_fact("   ") == "The user's name is Owner."
    monkeypatch.setenv("OWNER_NAME", "Grace Hopper")
    assert memory.canonical_name_fact() == "The user's name is Grace Hopper."

    path = db(tmp_path)
    memory.save_memory("Old note: Rilman called.", db_path=path)
    assert memory.replace_legacy_name_memories(db_path=path, owner_name="  Ada   Lovelace ") == 1
    assert [row["fact"] for row in memory.list_memories(db_path=path)] == [
        "The user's name is Ada Lovelace."
    ]


# --------------------------------------------------------------------------- reminders
def test_reminders_table_schema_and_coexists_with_memories(tmp_path):
    path = db(tmp_path)
    memory.save_memory("The caller likes mangoes.", db_path=path)
    memory.save_reminder("Take medicine", "2026-12-29T21:30", db_path=path)

    with sqlite3.connect(path) as conn:
        columns = [(row[1], row[2], row[3], row[4], row[5]) for row in conn.execute("PRAGMA table_info(reminders)")]
        row = conn.execute("SELECT id, message, trigger_at_iso, done, created_at FROM reminders").fetchone()
    # (name, type, notnull, default, pk)
    assert columns == [
        ("id", "INTEGER", 0, None, 1),
        ("message", "TEXT", 1, None, 0),
        ("trigger_at_iso", "TEXT", 1, None, 0),
        ("done", "INTEGER", 1, "0", 0),
        ("created_at", "TEXT", 1, None, 0),
        ("channel", "TEXT", 1, "'call'", 0),
    ]
    assert row[0] == 1 and row[1] == "Take medicine" and row[2] == "2026-12-29T21:30:00+05:00" and row[3] == 0
    datetime.fromisoformat(row[4])
    # Adding the reminders table never disturbed the existing memories table.
    assert [item["fact"] for item in memory.list_memories(db_path=path)] == ["The caller likes mangoes."]


def test_existing_database_without_reminders_table_gets_it_on_next_use(tmp_path):
    path = db(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, fact TEXT NOT NULL, created_at TEXT NOT NULL)")
        conn.commit()
    assert memory.list_pending_reminders(db_path=path) == []
    assert memory.save_reminder("Call the dentist", "2026-12-30T09:00", db_path=path) == 1
    assert [row["message"] for row in memory.list_pending_reminders(db_path=path)] == ["Call the dentist"]


def test_save_reminder_normalises_to_pkt_cleans_and_validates(tmp_path):
    path = db(tmp_path)
    first = memory.save_reminder("  Take   medicine  ", "2026-12-29T16:30:00Z", db_path=path)  # 9:30 PM PKT
    second = memory.save_reminder("Call Ali", "2026-12-30T09:00:00+05:00", db_path=path)
    third = memory.save_reminder("Dentist", "2026-12-30T04:00", db_path=path)  # naive = PKT
    assert first == 1 and second == 2 and third == 3
    rows = memory.list_pending_reminders(db_path=path)
    assert [row["trigger_at_iso"] for row in rows] == [
        "2026-12-29T21:30:00+05:00",  # sorted soonest first
        "2026-12-30T04:00:00+05:00",
        "2026-12-30T09:00:00+05:00",
    ]
    assert rows[0] == {
        "id": 1,
        "message": "Take medicine",
        "trigger_at_iso": "2026-12-29T21:30:00+05:00",
        "channel": "call",
        "created_at": rows[0]["created_at"],
    }

    clean = db(tmp_path / "clean")
    assert memory.save_reminder("   ", "2026-12-29T21:30", db_path=clean) is None
    assert memory.save_reminder("Take medicine", "", db_path=clean) is None
    assert memory.save_reminder("Take medicine", "tonight at ten", db_path=clean) is None
    assert memory.save_reminder("Take medicine", "2026-13-40T25:99", db_path=clean) is None
    assert not clean.exists()  # invalid input never creates the database


def test_legacy_reminders_table_gains_channel_column_on_next_use(tmp_path):
    # A pre-channel database: the reminders table has no channel column and one pending row.
    path = db(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, message TEXT NOT NULL, "
            "trigger_at_iso TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO reminders (message, trigger_at_iso, done, created_at) VALUES (?, ?, 0, ?)",
            ("Old reminder", "2026-12-29T21:30:00+05:00", "2026-12-29T10:00:00+00:00"),
        )
        conn.commit()
    rows = memory.list_pending_reminders(db_path=path)
    assert [(row["message"], row["channel"]) for row in rows] == [("Old reminder", "call")]
    with sqlite3.connect(path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(reminders)")]
    assert "channel" in columns
    # New reminders can use the new column; the migrated row keeps its "call" default.
    assert memory.save_reminder("DM me", "2026-12-29T21:31", channel="dm", db_path=path) == 2
    rows = memory.list_pending_reminders(db_path=path)
    assert [(row["message"], row["channel"]) for row in rows] == [("Old reminder", "call"), ("DM me", "dm")]


def test_save_reminder_normalises_channel_to_call_or_dm(tmp_path):
    path = db(tmp_path)
    memory.save_reminder("Default", "2026-12-29T21:30", db_path=path)
    memory.save_reminder("Upper DM", "2026-12-29T21:31", channel="  DM ", db_path=path)
    memory.save_reminder("Explicit call", "2026-12-29T21:32", channel="call", db_path=path)
    for bad in ("text", "sms", "", None, "instagram", 7):
        memory.save_reminder(f"Unknown {bad!r}", "2026-12-29T21:33", channel=bad, db_path=path)
    rows = memory.list_pending_reminders(db_path=path)
    assert [(row["message"], row["channel"]) for row in rows] == [
        ("Default", "call"),
        ("Upper DM", "dm"),
        ("Explicit call", "call"),
        ("Unknown 'text'", "call"),
        ("Unknown 'sms'", "call"),
        ("Unknown ''", "call"),
        ("Unknown None", "call"),
        ("Unknown 'instagram'", "call"),
        ("Unknown 7", "call"),
    ]
    due = memory.get_due_reminders("2026-12-30T00:00", db_path=path)
    assert [(row["message"], row["channel"]) for row in due][:2] == [("Default", "call"), ("Upper DM", "dm")]


def test_long_reminder_messages_are_capped(tmp_path):
    path = db(tmp_path)
    memory.save_reminder("x" * 900, "2026-12-29T21:30", db_path=path)
    message = memory.list_pending_reminders(db_path=path)[0]["message"]
    assert len(message) == memory.MAX_REMINDER_CHARS
    assert message.endswith("...")


def test_list_pending_reminders_orders_by_trigger_then_id(tmp_path):
    path = db(tmp_path)
    memory.save_reminder("Later", "2026-12-31T08:00", db_path=path)
    memory.save_reminder("First nine-thirty", "2026-12-29T21:30", db_path=path)
    memory.save_reminder("Second nine-thirty", "2026-12-30T21:30", db_path=path)
    memory.save_reminder("Same time", "2026-12-29T21:30", db_path=path)
    messages = [row["message"] for row in memory.list_pending_reminders(db_path=path)]
    assert messages == ["First nine-thirty", "Same time", "Second nine-thirty", "Later"]


def test_get_due_reminders_boundaries_offsets_and_bad_now(tmp_path):
    path = db(tmp_path)
    memory.save_reminder("Past", "2026-12-29T20:00", db_path=path)
    memory.save_reminder("Exact", "2026-12-29T21:30", db_path=path)
    memory.save_reminder("Future", "2026-12-29T21:31", db_path=path)

    assert [row["message"] for row in memory.get_due_reminders("2026-12-29T21:30:00+05:00", db_path=path)] == [
        "Past", "Exact",
    ]
    # 16:30 UTC is 21:30 PKT; the comparison is timezone-aware, not a plain string compare.
    assert [row["message"] for row in memory.get_due_reminders("2026-12-29T16:30:00Z", db_path=path)] == [
        "Past", "Exact",
    ]
    assert [row["message"] for row in memory.get_due_reminders("2026-12-29T21:30", db_path=path)] == ["Past", "Exact"]
    assert [row["message"] for row in memory.get_due_reminders("2026-12-29T20:59:59+05:00", db_path=path)] == ["Past"]
    # 14:59:59 UTC is 19:59:59 PKT, one second before the earliest reminder.
    assert memory.get_due_reminders("2026-12-29T14:59:59+00:00", db_path=path) == []
    assert memory.get_due_reminders("not a date", db_path=path) == []
    assert memory.get_due_reminders("", db_path=path) == []
    assert memory.get_due_reminders(None, db_path=path) == []


def test_mark_reminder_done_is_one_way_and_hides_from_pending_and_due(tmp_path):
    path = db(tmp_path)
    first = memory.save_reminder("Take medicine", "2026-12-29T21:30", db_path=path)
    second = memory.save_reminder("Call Ali", "2026-12-29T21:30", db_path=path)

    assert memory.mark_reminder_done(first, db_path=path) is True
    assert memory.mark_reminder_done(first, db_path=path) is False  # already done
    assert memory.mark_reminder_done(999, db_path=path) is False
    for bad in (None, "", "abc", 0, -3, "#x"):
        assert memory.mark_reminder_done(bad, db_path=path) is False
    assert memory.mark_reminder_done(f"#{second}", db_path=path) is True

    assert memory.list_pending_reminders(db_path=path) == []
    assert memory.get_due_reminders("2026-12-30T00:00", db_path=path) == []
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT id, done FROM reminders ORDER BY id").fetchall() == [(1, 1), (2, 1)]


def test_delete_reminder_removes_by_id_and_handles_misses(tmp_path):
    path = db(tmp_path)
    first = memory.save_reminder("Take medicine", "2026-12-29T21:30", db_path=path)
    second = memory.save_reminder("Call Ali", "2026-12-30T09:00", db_path=path)

    assert memory.delete_reminder(first, db_path=path) is True
    assert memory.delete_reminder(first, db_path=path) is False  # already gone
    assert memory.delete_reminder(999, db_path=path) is False
    for bad in (None, "", "abc", 0, -1):
        assert memory.delete_reminder(bad, db_path=path) is False
    assert [row["id"] for row in memory.list_pending_reminders(db_path=path)] == [second]
    assert memory.delete_reminder(f"#{second}", db_path=path) is True
    assert memory.list_pending_reminders(db_path=path) == []


def test_reminders_persist_across_connections_and_use_env_path(tmp_path, monkeypatch):
    path = db(tmp_path)
    memory.save_reminder("Persisted reminder", "2026-12-29T21:30", db_path=path)
    assert [row["message"] for row in memory.list_pending_reminders(db_path=path)] == ["Persisted reminder"]

    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "env.db"))
    memory.save_reminder("Env reminder", "2026-12-29T22:00")
    assert [row["message"] for row in memory.list_pending_reminders()] == ["Env reminder"]


# --------------------------------------------------------------------------- seen_emails
def test_seen_emails_table_is_created_with_the_expected_columns(tmp_path):
    path = db(tmp_path)
    memory.mark_email_seen("<abc@example.com>", db_path=path)
    with sqlite3.connect(path) as conn:
        columns = [(row[1], row[2], row[5]) for row in conn.execute("PRAGMA table_info(seen_emails)")]
    assert columns == [
        ("message_id", "TEXT", 1),
        ("mailbox", "TEXT", 0),
        ("sender", "TEXT", 0),
        ("subject", "TEXT", 0),
        ("email_date", "TEXT", 0),
        ("important", "INTEGER", 0),
        ("summary", "TEXT", 0),
        ("processed_at", "TEXT", 0),
    ]


def test_mark_email_seen_is_first_write_wins_and_round_trips(tmp_path):
    path = db(tmp_path)
    assert memory.is_email_seen("<abc@example.com>", db_path=path) is False
    assert memory.get_seen_email("<abc@example.com>", db_path=path) is None

    created = memory.mark_email_seen(
        "  <abc@example.com>  ",
        mailbox="Work",
        sender="Ali Khan <ali@example.com>",
        subject="Dinner tonight?",
        email_date="Tue, 29 Dec 2026 18:00:00 +0500",
        important=True,
        summary="Ali asked if you are free for dinner tonight.",
        db_path=path,
    )
    assert created is True
    assert memory.is_email_seen("<abc@example.com>", db_path=path) is True
    row = memory.get_seen_email("<abc@example.com>", db_path=path)
    assert row["message_id"] == "<abc@example.com>"
    assert row["mailbox"] == "Work"
    assert row["sender"] == "Ali Khan <ali@example.com>"
    assert row["subject"] == "Dinner tonight?"
    assert row["date"] == "Tue, 29 Dec 2026 18:00:00 +0500"
    assert row["important"] is True
    assert row["summary"] == "Ali asked if you are free for dinner tonight."
    datetime.fromisoformat(row["processed_at"])  # valid ISO timestamp

    # A second mark with different details never overwrites the first triage result.
    again = memory.mark_email_seen(
        "<abc@example.com>", mailbox="Personal", important=False, summary="A promo.", db_path=path
    )
    assert again is False
    unchanged = memory.get_seen_email("<abc@example.com>", db_path=path)
    assert unchanged["mailbox"] == "Work" and unchanged["important"] is True
    assert unchanged["summary"] == "Ali asked if you are free for dinner tonight."


def test_seen_email_marking_cleans_input_and_caps_long_fields(tmp_path):
    path = db(tmp_path)
    assert memory.mark_email_seen("   ", db_path=path) is False
    assert memory.mark_email_seen(None, db_path=path) is False
    assert memory.mark_email_seen("", summary="ignored", db_path=path) is False
    long_summary = "word " * 200
    assert memory.mark_email_seen(
        "<  big@example.com >".replace(" ", ""),
        mailbox="  Work\n Mailbox ",
        sender="Ali   Khan",
        subject="x" * 500,
        important=True,
        summary=long_summary,
        db_path=path,
    ) is True
    row = memory.get_seen_email("<big@example.com>", db_path=path)
    assert row["mailbox"] == "Work Mailbox"
    assert row["sender"] == "Ali Khan"
    assert len(row["subject"]) == memory.MAX_EMAIL_FIELD_CHARS and row["subject"].endswith("...")
    assert len(row["summary"]) == memory.MAX_EMAIL_SUMMARY_CHARS and row["summary"].endswith("...")
    assert row["important"] is True
    # Long ids are capped and still found consistently on lookup.
    long_id = "<" + "a" * 400 + "@example.com>"
    assert memory.mark_email_seen(long_id, db_path=path) is True
    assert memory.is_email_seen(long_id[: memory.MAX_EMAIL_ID_CHARS], db_path=path) is True
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM seen_emails").fetchone()[0] == 2


def test_seen_emails_coexist_with_memories_and_reminders_in_one_file(tmp_path):
    path = db(tmp_path)
    memory.save_memory("Likes chai.", db_path=path)
    reminder_id = memory.save_reminder("Call the dentist", "2026-12-30T09:00", db_path=path)
    assert memory.mark_email_seen(
        "<shared@example.com>", mailbox="Work", important=False, summary="A newsletter.", db_path=path
    ) is True
    assert [row["fact"] for row in memory.list_memories(db_path=path)] == ["Likes chai."]
    assert [row["id"] for row in memory.list_pending_reminders(db_path=path)] == [reminder_id]
    assert memory.get_seen_email("<shared@example.com>", db_path=path)["important"] is False

    # The default env path is honoured by the email helpers as well.
    env_path = tmp_path / "env.db"
    import os

    old = os.environ.get("MEMORY_DB_PATH")
    os.environ["MEMORY_DB_PATH"] = str(env_path)
    try:
        assert memory.mark_email_seen("<env@example.com>", important=True, summary="Env mail.") is True
        assert memory.get_seen_email("<env@example.com>")["summary"] == "Env mail."
    finally:
        if old is None:
            os.environ.pop("MEMORY_DB_PATH", None)
        else:
            os.environ["MEMORY_DB_PATH"] = old
    assert env_path.is_file()
