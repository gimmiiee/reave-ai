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
        "The user's name is spelled Ghilman and pronounced Ghilmaan.",
    ]
    assert memory.CANONICAL_NAME_FACT == "The user's name is spelled Ghilman and pronounced Ghilmaan."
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
