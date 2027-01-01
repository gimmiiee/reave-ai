from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

import ddgs
from app import memory, tools

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _isolated_memory_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "memory.db"))


# --------------------------------------------------------------------------- get_current_time
def test_get_current_time_formats_pkt():
    moment = datetime(2026, 12, 29, 11, 5, tzinfo=UTC)  # 4:05 PM in Pakistan
    assert tools.get_current_time(moment) == "Tuesday, 29 December 2026, 4:05 PM PKT"
    midnight = datetime(2026, 12, 28, 19, 0, tzinfo=UTC)  # 12:00 AM next day in Pakistan
    assert tools.get_current_time(midnight) == "Tuesday, 29 December 2026, 12:00 AM PKT"
    morning = datetime(2026, 7, 1, 2, 30, tzinfo=UTC)  # 7:30 AM, PKT never observes DST
    assert tools.get_current_time(morning) == "Wednesday, 1 July 2026, 7:30 AM PKT"


def test_get_current_time_defaults_to_now():
    text = tools.get_current_time()
    assert text.endswith(" PKT")
    assert any(day in text for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))


# --------------------------------------------------------------------------- schemas
def test_tool_schemas_are_openai_compatible():
    names = [schema["function"]["name"] for schema in tools.TOOL_SCHEMAS]
    assert names == [
        "get_current_time",
        "web_search",
        "remember_fact",
        "forget_fact",
        "list_calendar_events",
        "create_calendar_event",
        "set_reminder",
        "list_reminders",
        "cancel_reminder",
        "check_emails",
        "send_email",
    ]
    assert set(tools.TOOL_EXECUTORS) == set(names)
    for schema in tools.TOOL_SCHEMAS:
        assert schema["type"] == "function"
        function = schema["function"]
        assert function["description"]
        assert function["parameters"]["type"] == "object"
        assert function["parameters"]["additionalProperties"] is False
    required = {s["function"]["name"]: s["function"]["parameters"]["required"] for s in tools.TOOL_SCHEMAS}
    assert required == {
        "get_current_time": [],
        "web_search": ["query"],
        "remember_fact": ["fact"],
        "forget_fact": ["keyword"],
        "list_calendar_events": [],
        "create_calendar_event": ["title", "start_iso"],
        "set_reminder": ["message", "trigger_at_iso"],
        "list_reminders": [],
        "cancel_reminder": ["reminder_id"],
        "check_emails": [],
        "send_email": ["mailbox_name", "to_address", "subject", "body"],
    }
    set_reminder_schema = next(s for s in tools.TOOL_SCHEMAS if s["function"]["name"] == "set_reminder")
    assert "get_current_time" in set_reminder_schema["function"]["description"]
    assert "in 5 minutes" in set_reminder_schema["function"]["description"]
    set_reminder_params = set_reminder_schema["function"]["parameters"]
    assert "channel" not in set_reminder_params["required"]
    channel_schema = set_reminder_params["properties"]["channel"]
    assert channel_schema["type"] == "string" and channel_schema["enum"] == ["call", "dm"]
    assert "text" in channel_schema["description"].lower() and "dm" in channel_schema["description"].lower()
    reminder_description = set_reminder_schema["function"]["description"]
    assert "NEW reminder" in reminder_description
    assert "never call it again" in reminder_description
    send_schema = next(s for s in tools.TOOL_SCHEMAS if s["function"]["name"] == "send_email")
    assert "confirm" in send_schema["function"]["description"].lower()
    assert send_schema["function"]["parameters"]["properties"]["in_reply_to"]["type"] == "string"
    check_schema = next(s for s in tools.TOOL_SCHEMAS if s["function"]["name"] == "check_emails")
    assert check_schema["function"]["parameters"]["properties"]["mailbox_name"]["type"] == "string"


# --------------------------------------------------------------------------- web_search
class FakeDDGS:
    calls: list[tuple] = []
    results: list = []
    error: Exception | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def text(self, query, **kwargs):
        FakeDDGS.calls.append((query, kwargs))
        if FakeDDGS.error is not None:
            raise FakeDDGS.error
        return FakeDDGS.results


@pytest.fixture
def fake_ddgs(monkeypatch):
    FakeDDGS.calls = []
    FakeDDGS.results = []
    FakeDDGS.error = None
    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)
    return FakeDDGS


def test_web_search_uses_ddgs_auto_backend_and_returns_three_compact_results(fake_ddgs):
    fake_ddgs.results = [
        {"title": "First result", "href": "https://one.example/a", "body": "First snippet text."},
        {"title": "Second result", "href": "https://two.example/b", "body": "x" * 400},
        {"title": "Third result", "href": "https://three.example/c", "body": "Third   snippet\nwith whitespace."},
        {"title": "Fourth result", "href": "https://four.example/d", "body": "Should never appear."},
    ]
    text = tools.web_search("  pakistan   cricket score ")
    assert fake_ddgs.calls == [("pakistan cricket score", {"backend": "auto", "max_results": 3})]
    lines = text.splitlines()
    assert len(lines) == 3
    assert lines[0] == "First result: First snippet text."
    assert lines[1].startswith("Second result: xxx")
    assert lines[1].endswith("...") and len(lines[1]) < 200
    assert lines[2] == "Third result: Third snippet with whitespace."
    assert "Fourth" not in text and "Should never appear" not in text
    assert "http" not in text  # URLs are never part of the output
    assert len(text) <= tools.MAX_SEARCH_CHARS + 3


def test_web_search_handles_failures_and_empty_results(fake_ddgs):
    assert "no search query" in tools.web_search("   ").lower()
    assert fake_ddgs.calls == []  # blank queries never hit the network

    fake_ddgs.results = []
    assert tools.web_search("anything") == "No search results were found."

    fake_ddgs.error = RuntimeError("rate limited")
    text = tools.web_search("anything")
    assert text.startswith("Web search failed (RuntimeError)")
    assert "could not look it up" in text


def test_web_search_catches_constructor_errors(monkeypatch):
    class BrokenDDGS:
        def __init__(self):
            raise OSError("network down")

    monkeypatch.setattr(ddgs, "DDGS", BrokenDDGS)
    text = tools.web_search("anything")
    assert text.startswith("Web search failed (OSError)")


# --------------------------------------------------------------------------- memory tools
def test_remember_and_forget_fact_use_sqlite():
    saved = tools.remember_fact("  The caller's favourite tea is cardamom chai. ")
    assert "Saved to memory" in saved and "cardamom chai" in saved
    rows = memory.list_memories()
    assert [row["fact"] for row in rows] == ["The caller's favourite tea is cardamom chai."]

    duplicate = tools.remember_fact("The caller's favourite tea is cardamom chai.")
    assert "number 1" in duplicate
    assert len(memory.list_memories()) == 1

    assert tools.forget_fact("CARDAMOM") == "Forgotten."
    assert memory.list_memories() == []
    assert tools.forget_fact("cardamom").startswith("No stored memory matched")

    tools.remember_fact("Fact one about the caller.")
    tools.remember_fact("Fact two about the caller.")
    assert tools.forget_fact("about the caller") == "Forgot 2 matching memories."


def test_remember_and_forget_fact_reject_blank_input():
    assert "empty" in tools.remember_fact("   ").lower()
    assert "empty" in tools.remember_fact(None).lower()
    assert "no keyword" in tools.forget_fact("   ").lower()
    assert memory.list_memories() == []


def test_memory_tool_errors_become_short_strings(monkeypatch):
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(memory, "save_memory", boom)
    monkeypatch.setattr(memory, "delete_memory", boom)
    assert "could not save" in tools.remember_fact("A fact.").lower()
    assert "could not update memory" in tools.forget_fact("fact").lower()


# --------------------------------------------------------------------------- reminders
NOW_PKT_EVENING = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)  # Tuesday, 29 December 2026, 9:00 PM PKT


def test_set_reminder_confirms_in_pkt_and_saves_row():
    text = tools.set_reminder("  Take   medicine ", "2026-12-29T21:30", now=NOW_PKT_EVENING)
    assert text == "I'll call you at 9:30 PM."
    rows = memory.list_pending_reminders()
    assert len(rows) == 1
    assert rows[0]["message"] == "Take medicine"
    assert rows[0]["trigger_at_iso"] == "2026-12-29T21:30:00+05:00"
    assert rows[0]["channel"] == "call"

    assert tools.set_reminder("Call Ali", "2026-12-30T09:15", now=NOW_PKT_EVENING) == (
        "I'll call you tomorrow at 9:15 AM."
    )
    assert tools.set_reminder("Pay rent", "2026-12-31T10:00", now=NOW_PKT_EVENING) == (
        "I'll call you on Thursday, 31 December at 10:00 AM."
    )
    assert tools.set_reminder("Dentist", "2027-01-05T08:00", now=NOW_PKT_EVENING) == (
        "I'll call you on Tuesday, 5 January 2027 at 8:00 AM."
    )
    assert tools.set_reminder("Midnight snack", "2026-12-30T00:00", now=NOW_PKT_EVENING) == (
        "I'll call you tomorrow at 12:00 AM."
    )
    assert tools.set_reminder("Lunch", "2026-12-30T12:00", now=NOW_PKT_EVENING) == (
        "I'll call you tomorrow at 12:00 PM."
    )
    assert len(memory.list_pending_reminders()) == 6


def test_set_reminder_dm_channel_confirms_and_saves_dm():
    text = tools.set_reminder("Text me back", "2026-12-29T21:30", channel="dm", now=NOW_PKT_EVENING)
    assert text == "I'll DM you at 9:30 PM."
    assert tools.set_reminder("Later DM", "2026-12-30T09:15", channel=" DM ", now=NOW_PKT_EVENING) == (
        "I'll DM you tomorrow at 9:15 AM."
    )
    assert tools.set_reminder("Far DM", "2027-01-05T08:00", channel="dm", now=NOW_PKT_EVENING) == (
        "I'll DM you on Tuesday, 5 January 2027 at 8:00 AM."
    )
    rows = memory.list_pending_reminders()
    assert [(row["message"], row["channel"]) for row in rows] == [
        ("Text me back", "dm"),
        ("Later DM", "dm"),
        ("Far DM", "dm"),
    ]
    # Anything other than "dm" is treated as the default call reminder.
    assert tools.set_reminder("SMS me", "2026-12-29T21:30", channel="sms", now=NOW_PKT_EVENING) == (
        "I'll call you at 9:30 PM."
    )
    sms_row = next(row for row in memory.list_pending_reminders() if row["message"] == "SMS me")
    assert sms_row["channel"] == "call"


def test_set_reminder_converts_other_offsets_to_pkt():
    # 16:30 UTC is 9:30 PM PKT, still "today" in Pakistan.
    assert tools.set_reminder("Evening walk", "2026-12-29T16:30:00Z", now=NOW_PKT_EVENING) == (
        "I'll call you at 9:30 PM."
    )
    assert tools.set_reminder("Explicit offset", "2026-12-29T22:45:00+05:00", now=NOW_PKT_EVENING) == (
        "I'll call you at 10:45 PM."
    )
    # 20:00 UTC on the 29th is already 1:00 AM on the 30th in Pakistan.
    assert tools.set_reminder("Late night", "2026-12-29T20:00:00Z", now=NOW_PKT_EVENING) == (
        "I'll call you tomorrow at 1:00 AM."
    )
    rows = memory.list_pending_reminders()
    assert [row["trigger_at_iso"] for row in rows] == [
        "2026-12-29T21:30:00+05:00",
        "2026-12-29T22:45:00+05:00",
        "2026-12-30T01:00:00+05:00",
    ]


def test_set_reminder_rejects_blank_past_and_unreadable_times_without_saving():
    assert tools.set_reminder("   ", "2026-12-29T21:30", now=NOW_PKT_EVENING) == (
        "I need to know what to remind you about, sir."
    )
    assert tools.set_reminder(None, "2026-12-29T21:30", now=NOW_PKT_EVENING) == (
        "I need to know what to remind you about, sir."
    )
    assert tools.set_reminder("Take medicine", "", now=NOW_PKT_EVENING) == (
        "I need a time for that reminder, sir, for example 2026-12-30T21:30."
    )
    for bad in ("in 5 minutes", "tonight at 10", "2026-13-01T10:00", "2026-12-29T25:99", "29-12-2026 21:30"):
        assert tools.set_reminder("Take medicine", bad, now=NOW_PKT_EVENING) == tools.INVALID_REMINDER_TIME_MESSAGE
    # Exactly now or earlier is refused so a reminder never fires in the past.
    assert "already passed" in tools.set_reminder("Take medicine", "2026-12-29T21:00", now=NOW_PKT_EVENING)
    assert "already passed" in tools.set_reminder("Take medicine", "2026-12-29T16:00:00Z", now=NOW_PKT_EVENING)
    assert memory.list_pending_reminders() == []


def test_set_reminder_caps_message_length_and_handles_database_errors(monkeypatch):
    text = tools.set_reminder("Y" * 900, "2026-12-29T21:30", now=NOW_PKT_EVENING)
    assert text == "I'll call you at 9:30 PM."
    saved = memory.list_pending_reminders()[0]["message"]
    assert len(saved) <= memory.MAX_REMINDER_CHARS and saved.endswith("...")

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(memory, "save_reminder", boom)
    assert "could not save" in tools.set_reminder("Take medicine", "2026-12-29T21:30", now=NOW_PKT_EVENING).lower()


def test_list_reminders_summarises_upcoming_pending_reminders():
    now = NOW_PKT_EVENING
    assert tools.list_reminders(now=now) == "You have no upcoming reminders, sir."

    tools.set_reminder("Dentist", "2027-01-05T09:00", now=now)
    assert tools.list_reminders(now=now) == (
        "You have 1 reminder: number 1, Dentist, on Tuesday, 5 January 2027 at 9:00 AM."
    )

    tools.set_reminder("Call Ali", "2026-12-30T10:00", now=now)
    tools.set_reminder("Take medicine", "2026-12-29T21:30", now=now)
    text = tools.list_reminders(now=now)
    assert text == (
        "You have 3 reminders: number 3, Take medicine, today at 9:30 PM, "
        "number 2, Call Ali, tomorrow at 10:00 AM, "
        "and number 1, Dentist, on Tuesday, 5 January 2027 at 9:00 AM."
    )


def test_list_reminders_shows_due_now_shortens_long_messages_and_caps_at_five():
    memory.save_reminder("Take medicine", "2026-12-29T21:00")
    later = datetime(2026, 12, 29, 16, 20, tzinfo=UTC)  # 9:20 PM PKT, reminder is overdue but pending
    assert tools.list_reminders(now=later) == "You have 1 reminder: number 1, Take medicine, due now."

    for index in range(2, 8):
        memory.save_reminder(f"Reminder {index}", "2026-12-29T21:30")
    text = tools.list_reminders(now=NOW_PKT_EVENING)
    # The first reminder (9:00 PM) is still pending and already overdue at 9:00 PM, so it reads "due now".
    assert text.startswith("You have 7 reminders: number 1, Take medicine, due now, number 2, Reminder 2, today at 9:30 PM,")
    assert "number 5, Reminder 5, today at 9:30 PM, and 2 more." in text
    assert "Reminder 6" not in text and "Reminder 7" not in text

    for row in memory.list_pending_reminders():
        memory.delete_reminder(row["id"])
    memory.save_reminder("word " * 80, "2026-12-29T21:30")
    long_text = tools.list_reminders(now=NOW_PKT_EVENING)
    assert long_text.startswith("You have 1 reminder: number 8, word word")
    assert "..., today at 9:30 PM." in long_text  # message is shortened, time still spoken
    assert len(long_text) < 180


def test_cancel_reminder_deletes_pending_only_and_validates_ids():
    first = memory.save_reminder("Take medicine", "2026-12-29T21:30")
    second = memory.save_reminder("Call Ali", "2026-12-30T09:00")

    assert tools.cancel_reminder(first) == "Cancelled reminder number 1, sir."
    assert [row["id"] for row in memory.list_pending_reminders()] == [second]
    assert tools.cancel_reminder(first) == "I couldn't find a pending reminder with number 1, sir."
    assert tools.cancel_reminder(f"#{second}") == "Cancelled reminder number 2, sir."
    assert memory.list_pending_reminders() == []

    # A reminder that already fired (done) is not cancellable through the tool.
    done = memory.save_reminder("Already fired", "2026-12-29T21:00")
    memory.mark_reminder_done(done)
    assert tools.cancel_reminder(done) == "I couldn't find a pending reminder with number 3, sir."

    for bad in ("", "   ", "abc", 0, -2, None):
        assert tools.cancel_reminder(bad) == "Tell me the number of the reminder to cancel, sir."


def test_reminder_tool_errors_become_short_strings(monkeypatch):
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(memory, "list_pending_reminders", boom)
    assert "could not read your reminders" in tools.list_reminders().lower()
    assert "could not update your reminders" in tools.cancel_reminder(1).lower()


# --------------------------------------------------------------------------- dispatch
async def test_run_tool_dispatches_each_tool_and_never_raises(fake_ddgs, monkeypatch):
    fake_ddgs.results = [{"title": "Headline", "body": "Something happened."}]
    assert (await tools.run_tool("get_current_time", {})).endswith(" PKT")
    assert "Headline: Something happened." == await tools.run_tool("web_search", {"query": "news"})
    assert "Saved to memory" in await tools.run_tool("remember_fact", {"fact": "Likes filter coffee."})
    assert await tools.run_tool("forget_fact", {"keyword": "coffee"}) == "Forgotten."
    assert await tools.run_tool("launch_missiles", {}) == "Unknown tool: launch_missiles."

    def explode(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(tools, "web_search", explode)
    assert await tools.run_tool("web_search", {"query": "x"}) == "The web_search tool failed."


async def test_run_tool_dispatches_calendar_tools(monkeypatch):
    calls = []

    def fake_list(date_str=None):
        calls.append(("list", date_str))
        return "You have nothing on your calendar for Wednesday, 30 December 2026."

    def fake_create(title, start_iso, duration_minutes=30):
        calls.append(("create", title, start_iso, duration_minutes))
        return "Done, sir."

    monkeypatch.setattr(tools.calendar_tool, "list_calendar_events", fake_list)
    monkeypatch.setattr(tools.calendar_tool, "create_calendar_event", fake_create)

    listed = "You have nothing on your calendar for Wednesday, 30 December 2026."
    assert await tools.run_tool("list_calendar_events", {}) == listed
    assert await tools.run_tool("list_calendar_events", {"date": "2026-12-30"}) == listed
    assert await tools.run_tool("list_calendar_events", {"date_str": "2026-12-31"}) == listed
    assert await tools.run_tool(
        "create_calendar_event", {"title": "Dentist", "start_iso": "2026-12-30T15:00", "duration_minutes": 45}
    ) == "Done, sir."
    assert await tools.run_tool(
        "create_calendar_event", {"title": "Call Ali", "start_iso": "2026-12-30T16:00"}
    ) == "Done, sir."
    assert calls == [
        ("list", None),
        ("list", "2026-12-30"),
        ("list", "2026-12-31"),
        ("create", "Dentist", "2026-12-30T15:00", 45),
        ("create", "Call Ali", "2026-12-30T16:00", 30),
    ]


async def test_calendar_tools_fail_gracefully_when_unconfigured_or_broken(monkeypatch):
    monkeypatch.delenv("GOOGLE_CALENDAR_CREDENTIALS_JSON", raising=False)
    monkeypatch.delenv("GOOGLE_CALENDAR_ID", raising=False)
    assert await tools.run_tool("list_calendar_events", {}) == tools.calendar_tool.NOT_CONFIGURED_MESSAGE
    assert (
        await tools.run_tool("create_calendar_event", {"title": "Dentist", "start_iso": "2026-12-30T15:00"})
        == tools.calendar_tool.NOT_CONFIGURED_MESSAGE
    )

    def explode(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(tools.calendar_tool, "create_calendar_event", explode)
    assert (
        await tools.run_tool("create_calendar_event", {"title": "Dentist", "start_iso": "2026-12-30T15:00"})
        == "The create_calendar_event tool failed."
    )


async def test_run_tool_dispatches_reminder_tools(monkeypatch):
    calls = []

    def fake_set(message, trigger_at_iso, *, channel="call"):
        calls.append(("set", message, trigger_at_iso, channel))
        return "I'll call you at 9:30 PM." if channel == "call" else "I'll DM you at 9:30 PM."

    def fake_list():
        calls.append(("list",))
        return "You have no upcoming reminders, sir."

    def fake_cancel(reminder_id):
        calls.append(("cancel", reminder_id))
        return "Cancelled reminder number 3, sir."

    monkeypatch.setattr(tools, "set_reminder", fake_set)
    monkeypatch.setattr(tools, "list_reminders", fake_list)
    monkeypatch.setattr(tools, "cancel_reminder", fake_cancel)

    assert await tools.run_tool(
        "set_reminder", {"message": "Take medicine", "trigger_at_iso": "2026-12-29T21:30", "db_path": "/evil"}
    ) == "I'll call you at 9:30 PM."
    assert await tools.run_tool(
        "set_reminder",
        {"message": "Text me", "trigger_at_iso": "2026-12-29T21:30", "channel": "dm"},
    ) == "I'll DM you at 9:30 PM."
    assert await tools.run_tool("list_reminders", {}) == "You have no upcoming reminders, sir."
    assert await tools.run_tool("cancel_reminder", {"reminder_id": 3}) == "Cancelled reminder number 3, sir."
    assert await tools.run_tool("cancel_reminder", {"reminder_id": "4"}) == "Cancelled reminder number 3, sir."
    assert calls == [
        ("set", "Take medicine", "2026-12-29T21:30", "call"),
        ("set", "Text me", "2026-12-29T21:30", "dm"),
        ("list",),
        ("cancel", 3),
        ("cancel", "4"),
    ]

    def explode(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(tools, "set_reminder", explode)
    assert (
        await tools.run_tool("set_reminder", {"message": "x", "trigger_at_iso": "2026-12-29T21:30"})
        == "The set_reminder tool failed."
    )


async def test_run_tool_only_forwards_expected_arguments(tmp_path, monkeypatch, fake_ddgs):
    # Model-supplied extras like db_path or now must be ignored.
    evil = tmp_path / "evil.db"
    result = await tools.run_tool(
        "remember_fact", {"fact": "Safe fact.", "db_path": str(evil), "now": "2000-01-01"}
    )
    assert "Saved to memory" in result
    assert not evil.exists()
    assert [row["fact"] for row in memory.list_memories()] == ["Safe fact."]

    assert "Search failed: no search query" in await tools.run_tool("web_search", {"query": None})
    clock = await tools.run_tool("get_current_time", {"now": "1999-01-01T00:00:00+00:00"})
    assert clock != "Friday, 1 January 1999, 5:00 AM PKT"  # a model-supplied "now" is ignored


# --------------------------------------------------------------------------- email tools
def test_email_tool_executors_wrap_email_watcher_and_never_raise(monkeypatch):
    from app import email_watcher

    checked: list = []
    sent: list = []

    def fake_check(mailbox_name=None):
        checked.append(mailbox_name)
        return "1 important unread email in the Work mailbox: 1. From Ali: dinner."

    def fake_send(mailbox_name, to_address, subject, body, in_reply_to=None):
        sent.append((mailbox_name, to_address, subject, body, in_reply_to))
        return "Sent the email to ali@example.com from the Work mailbox: Hi."

    monkeypatch.setattr(email_watcher, "check_emails_text", fake_check)
    monkeypatch.setattr(email_watcher, "send_email_text", fake_send)
    assert tools.check_emails() == "1 important unread email in the Work mailbox: 1. From Ali: dinner."
    assert tools.check_emails("Work") == "1 important unread email in the Work mailbox: 1. From Ali: dinner."
    assert checked == [None, "Work"]
    assert tools.send_email("Work", "ali@example.com", "Hi", "Body") == (
        "Sent the email to ali@example.com from the Work mailbox: Hi."
    )
    assert tools.send_email("Work", "ali@example.com", "Re: Hi", "Body", "<m1@example.com>") == (
        "Sent the email to ali@example.com from the Work mailbox: Hi."
    )
    assert sent == [
        ("Work", "ali@example.com", "Hi", "Body", None),
        ("Work", "ali@example.com", "Re: Hi", "Body", "<m1@example.com>"),
    ]

    def boom(*args, **kwargs):
        raise RuntimeError("mail server exploded")

    monkeypatch.setattr(email_watcher, "check_emails_text", boom)
    monkeypatch.setattr(email_watcher, "send_email_text", boom)
    assert tools.check_emails("Work") == "Could not check your email right now, sir."
    assert tools.send_email("Work", "ali@example.com", "Hi", "Body") == "Could not send that email right now, sir."


async def test_run_tool_dispatches_email_tools_and_coerces_arguments(monkeypatch):
    checked: list = []
    sent: list = []

    def fake_check(mailbox_name=None):
        checked.append(mailbox_name)
        return "No important unread emails in your mailboxes in the last 24 hours, sir."

    def fake_send(mailbox_name, to_address, subject, body, in_reply_to=None):
        sent.append((mailbox_name, to_address, subject, body, in_reply_to))
        return "Sent the email to ali@example.com from the Work mailbox: Hi."

    monkeypatch.setattr(tools, "check_emails", fake_check)
    monkeypatch.setattr(tools, "send_email", fake_send)
    assert set(tools.TOOL_EXECUTORS) == {s["function"]["name"] for s in tools.TOOL_SCHEMAS}
    assert await tools.run_tool("check_emails", {}) == (
        "No important unread emails in your mailboxes in the last 24 hours, sir."
    )
    assert await tools.run_tool("check_emails", {"mailbox_name": "Work"}) == (
        "No important unread emails in your mailboxes in the last 24 hours, sir."
    )
    assert await tools.run_tool("check_emails", {"mailbox_name": ""}) == (
        "No important unread emails in your mailboxes in the last 24 hours, sir."
    )
    assert checked == [None, "Work", None]

    assert await tools.run_tool(
        "send_email",
        {
            "mailbox_name": "Work",
            "to_address": "ali@example.com",
            "subject": "Re: Dinner",
            "body": "Eight works.",
            "in_reply_to": "<m1@example.com>",
            "db_path": "/evil",  # model-supplied extras are dropped
        },
    ) == "Sent the email to ali@example.com from the Work mailbox: Hi."
    assert await tools.run_tool(
        "send_email", {"mailbox_name": "Work", "to_address": "ali@example.com", "subject": "Hi", "body": "Body"}
    ) == "Sent the email to ali@example.com from the Work mailbox: Hi."
    assert await tools.run_tool(
        "send_email",
        {"mailbox_name": "Work", "to_address": "ali@example.com", "subject": "Hi", "body": "Body", "in_reply_to": ""},
    ) == "Sent the email to ali@example.com from the Work mailbox: Hi."
    # Missing or null fields become plain empty strings instead of "None".
    assert await tools.run_tool("send_email", {"mailbox_name": None, "to_address": 123}) == (
        "Sent the email to ali@example.com from the Work mailbox: Hi."
    )
    assert sent == [
        ("Work", "ali@example.com", "Re: Dinner", "Eight works.", "<m1@example.com>"),
        ("Work", "ali@example.com", "Hi", "Body", None),
        ("Work", "ali@example.com", "Hi", "Body", None),
        ("", "123", "", "", None),
    ]

    def explode(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(tools, "send_email", explode)
    assert await tools.run_tool(
        "send_email", {"mailbox_name": "Work", "to_address": "ali@example.com", "subject": "Hi", "body": "Body"}
    ) == "The send_email tool failed."
