from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app import memory
from app.brain import reminder_fallback_opener
from app.reminders import REMINDER_POLL_SECONDS, ReminderScheduler, pkt_now_iso
from conftest import make_settings, wait_until

PKT = timezone(timedelta(hours=5))


@pytest.fixture(autouse=True)
def _isolated_memory_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "memory.db"))


def pkt(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=PKT)


class FakeSip:
    def __init__(self, *, registered: bool = True, call_active: bool = False) -> None:
        self.registered = registered
        self.call_active = call_active
        self.calls: list[tuple[str, str, str]] = []  # (uri, spoken opener, original reminder text)
        self.error: Exception | None = None

    def place_call(self, uri: str, message: str = "", *, reminder: str = "") -> None:
        if self.error is not None:
            raise self.error
        self.calls.append((uri, message, reminder))


class FakeOpenerBrain:
    def __init__(self, opener: str = "Hey Owner, just a quick nudge about your medicine.", error=None, gate=None) -> None:
        self.opener = opener
        self.error = error
        self.gate = gate
        self.calls: list[tuple[str, datetime | None]] = []
        self.entered = asyncio.Event()

    async def compose_reminder_opener(self, message: str, *, now: datetime | None = None) -> str:
        self.calls.append((message, now))
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return self.opener


def make_scheduler(
    tmp_path, *, sip=None, brain=None, now=None, interval=REMINDER_POLL_SECONDS, send_dm=None, **settings_overrides
):
    settings = make_settings(**settings_overrides)
    sip = sip if sip is not None else FakeSip()
    brain = brain if brain is not None else FakeOpenerBrain()
    clock = {"now": now or pkt(2026, 12, 29, 21, 30)}
    scheduler = ReminderScheduler(
        settings=settings, sip=sip, brain=brain, send_dm=send_dm, interval=interval, now=lambda: clock["now"]
    )
    return scheduler, sip, brain, clock


def db_done(path) -> list[tuple[int, int]]:
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT id, done FROM reminders ORDER BY id").fetchall()


async def test_tick_marks_done_and_places_call_with_llm_written_opener(tmp_path):
    reminder_id = memory.save_reminder("take your medicine", "2026-12-29T21:30")
    now = pkt(2026, 12, 29, 21, 30, 5)
    scheduler, sip, brain, _ = make_scheduler(tmp_path, now=now)

    assert await scheduler.tick() == "take your medicine"
    # The spoken line is the LLM opener; the original reminder text rides along for the call's history note.
    assert sip.calls == [(
        "sip:owner@sip.linphone.org",
        "Hey Owner, just a quick nudge about your medicine.",
        "take your medicine",
    )]
    assert brain.calls == [("take your medicine", now)]
    assert memory.list_pending_reminders() == []
    assert db_done(tmp_path / "memory.db") == [(reminder_id, 1)]

    # The next tick finds nothing pending: a reminder can never make JARVIS call twice.
    assert await scheduler.tick() is None
    assert len(sip.calls) == 1


async def test_tick_skips_while_a_call_is_active_and_retries_on_the_next_tick(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30")
    sip = FakeSip(call_active=True)
    scheduler, sip, brain, _ = make_scheduler(tmp_path, sip=sip)

    assert await scheduler.tick() is None
    assert sip.calls == [] and brain.calls == []
    assert [row["message"] for row in memory.list_pending_reminders()] == ["take your medicine"]

    sip.call_active = False
    assert await scheduler.tick() == "take your medicine"
    assert len(sip.calls) == 1
    assert memory.list_pending_reminders() == []


async def test_tick_waits_until_sip_is_registered(tmp_path):
    memory.save_reminder("call Ali", "2026-12-29T21:30")
    sip = FakeSip(registered=False)
    scheduler, sip, brain, _ = make_scheduler(tmp_path, sip=sip)

    assert await scheduler.tick() is None
    assert sip.calls == [] and brain.calls == []
    assert len(memory.list_pending_reminders()) == 1

    sip.registered = True
    assert await scheduler.tick() == "call Ali"
    assert len(sip.calls) == 1


async def test_tick_ignores_empty_and_future_reminders(tmp_path):
    scheduler, sip, brain, clock = make_scheduler(tmp_path, now=pkt(2026, 12, 29, 21, 0))
    assert await scheduler.tick() is None  # no database yet is fine too
    assert sip.calls == [] and brain.calls == []

    memory.save_reminder("take your medicine", "2026-12-29T22:00")
    assert await scheduler.tick() is None
    assert sip.calls == [] and brain.calls == []
    assert len(memory.list_pending_reminders()) == 1

    clock["now"] = pkt(2026, 12, 29, 22, 0)
    assert await scheduler.tick() == "take your medicine"
    assert len(sip.calls) == 1


async def test_only_one_reminder_is_dispatched_per_tick_soonest_first(tmp_path):
    memory.save_reminder("later one", "2026-12-29T21:35")
    memory.save_reminder("earlier one", "2026-12-29T21:30")
    scheduler, sip, brain, _ = make_scheduler(tmp_path, now=pkt(2026, 12, 29, 21, 40))

    assert await scheduler.tick() == "earlier one"
    assert [row["message"] for row in memory.list_pending_reminders()] == ["later one"]
    assert len(sip.calls) == 1

    assert await scheduler.tick() == "later one"
    assert memory.list_pending_reminders() == []
    assert len(sip.calls) == 2


async def test_llm_failure_or_blank_opener_falls_back_but_still_calls(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30")
    scheduler, sip, brain, _ = make_scheduler(tmp_path, brain=FakeOpenerBrain(error=RuntimeError("groq down")))

    assert await scheduler.tick() == "take your medicine"
    assert sip.calls == [(
        "sip:owner@sip.linphone.org",
        "Just a quick nudge, sir: take your medicine.",
        "take your medicine",
    )]
    assert sip.calls[0][1] == reminder_fallback_opener("take your medicine")
    assert "Reminder:" not in sip.calls[0][1] and "Owner" not in sip.calls[0][1]

    for blank in ("", "   "):
        memory.save_reminder("call the dentist", "2026-12-29T21:30")
        scheduler._brain = FakeOpenerBrain(opener=blank)
        assert await scheduler.tick() == "call the dentist"
        assert sip.calls[-1] == (
            "sip:owner@sip.linphone.org",
            "Just a quick nudge, sir: call the dentist.",
            "call the dentist",
        )


async def test_target_uri_comes_from_settings(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30")
    scheduler, sip, brain, _ = make_scheduler(tmp_path, TARGET_SIP_URI="sip:friend@sip.linphone.org")

    assert await scheduler.tick() == "take your medicine"
    assert sip.calls[0] == (
        "sip:friend@sip.linphone.org",
        "Hey Owner, just a quick nudge about your medicine.",
        "take your medicine",
    )


async def test_marking_done_happens_before_a_slow_llm_so_no_double_call(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30")
    gate = asyncio.Event()
    brain = FakeOpenerBrain(gate=gate)
    scheduler, sip, brain, _ = make_scheduler(tmp_path, brain=brain)

    first = asyncio.create_task(scheduler.tick())
    assert await wait_until(lambda: brain.entered.is_set(), 2.0)
    # While Groq is still writing the opener, the reminder is already marked done.
    assert memory.list_pending_reminders() == []
    assert sip.calls == []

    # An overlapping tick (or another process sharing the DB) cannot pick it up again.
    assert await scheduler.tick() is None
    assert len(brain.calls) == 1

    gate.set()
    assert await first == "take your medicine"
    assert len(sip.calls) == 1
    assert len(brain.calls) == 1


async def test_database_read_and_mark_failures_are_swallowed(tmp_path, monkeypatch):
    scheduler, sip, brain, _ = make_scheduler(tmp_path)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    real_due = memory.get_due_reminders
    real_mark = memory.mark_reminder_done
    try:
        monkeypatch.setattr(memory, "get_due_reminders", boom)
        assert await scheduler.tick() is None
        assert sip.calls == [] and brain.calls == []
        monkeypatch.setattr(memory, "get_due_reminders", real_due)

        memory.save_reminder("take your medicine", "2026-12-29T21:30")
        monkeypatch.setattr(memory, "mark_reminder_done", boom)
        assert await scheduler.tick() is None
        assert sip.calls == [] and brain.calls == []
        assert len(memory.list_pending_reminders()) == 1
        monkeypatch.setattr(memory, "mark_reminder_done", real_mark)

        # False means another tick or process already marked it done: stay quiet.
        monkeypatch.setattr(memory, "mark_reminder_done", lambda *args, **kwargs: False)
        assert await scheduler.tick() is None
        assert sip.calls == [] and brain.calls == []
        assert len(memory.list_pending_reminders()) == 1
    finally:
        monkeypatch.setattr(memory, "get_due_reminders", real_due)
        monkeypatch.setattr(memory, "mark_reminder_done", real_mark)


async def test_place_call_failure_is_logged_and_the_reminder_is_not_retried(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30")
    sip = FakeSip()
    sip.error = RuntimeError("The SIP account is not registered with the SIP provider yet.")
    scheduler, sip, brain, _ = make_scheduler(tmp_path, sip=sip)

    assert await scheduler.tick() is None
    assert sip.calls == []
    assert memory.list_pending_reminders() == []  # marked done first, so it can never double-call
    assert db_done(tmp_path / "memory.db") == [(1, 1)]

    sip.error = None
    assert await scheduler.tick() is None
    assert sip.calls == []


async def test_background_loop_dispatches_and_stops_cleanly(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30")
    scheduler, sip, brain, _ = make_scheduler(tmp_path, interval=0.05, now=pkt(2026, 12, 29, 21, 30, 1))

    scheduler.start()
    scheduler.start()  # idempotent: a second start does not spawn another loop
    assert scheduler.running
    assert await wait_until(lambda: len(sip.calls) == 1, 2.0)
    assert memory.list_pending_reminders() == []

    await scheduler.stop()
    assert not scheduler.running

    # Once stopped, due reminders are left alone until a scheduler is running again.
    memory.save_reminder("after stop", "2026-12-29T21:30")
    await asyncio.sleep(0.2)
    assert len(sip.calls) == 1
    assert [row["message"] for row in memory.list_pending_reminders()] == ["after stop"]

    # A fresh scheduler picks it up immediately on its first tick.
    await scheduler.stop()  # stopping twice is harmless
    second = ReminderScheduler(
        settings=make_settings(), sip=sip, brain=brain, interval=0.05, now=lambda: pkt(2026, 12, 29, 21, 30, 1)
    )
    second.start()
    assert await wait_until(lambda: len(sip.calls) == 2, 2.0)
    await second.stop()


async def test_loop_survives_a_failing_tick(tmp_path, monkeypatch):
    scheduler, sip, brain, _ = make_scheduler(tmp_path, interval=0.05)
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("temporary glitch")
        return None

    monkeypatch.setattr(scheduler, "tick", flaky)
    scheduler.start()
    assert await wait_until(lambda: calls["n"] >= 2, 2.0)
    assert scheduler.running
    await scheduler.stop()
    assert not scheduler.running


async def test_dm_reminder_sends_a_dm_even_while_sip_is_unregistered_and_a_call_is_active(tmp_path):
    reminder_id = memory.save_reminder("take your medicine", "2026-12-29T21:30", channel="dm")
    sip = FakeSip(registered=False, call_active=True)
    sent: list[str] = []

    async def send_dm(text: str) -> bool:
        sent.append(text)
        return True

    scheduler, sip, brain, _ = make_scheduler(tmp_path, sip=sip, send_dm=send_dm)

    assert await scheduler.tick() == "take your medicine"
    assert sent == ["Reminder: take your medicine"]
    # DM delivery never dials, never asks the brain for a call opener, and ignores SIP/call state.
    assert sip.calls == [] and brain.calls == []
    assert memory.list_pending_reminders() == []
    assert db_done(tmp_path / "memory.db") == [(reminder_id, 1)]

    # Marked done before sending: a second tick cannot send the DM twice.
    assert await scheduler.tick() is None
    assert sent == ["Reminder: take your medicine"]


async def test_dm_failure_is_logged_and_not_retried(tmp_path, caplog):
    memory.save_reminder("take your medicine", "2026-12-29T21:30", channel="dm")
    sent: list[str] = []

    async def rejects(text: str) -> bool:
        sent.append(text)
        return False

    scheduler, sip, brain, _ = make_scheduler(tmp_path, send_dm=rejects)
    with caplog.at_level("WARNING", logger="jarvis.reminders"):
        assert await scheduler.tick() is None
    assert sent == ["Reminder: take your medicine"]
    assert sip.calls == [] and brain.calls == []
    assert memory.list_pending_reminders() == []  # marked done first, so it can never double-send
    assert any("not be retried" in record.getMessage() for record in caplog.records)

    memory.save_reminder("call the dentist", "2026-12-29T21:30", channel="dm")
    attempted: list[str] = []

    async def explodes(text: str) -> bool:
        attempted.append(text)
        raise RuntimeError("graph down")

    scheduler._send_dm = explodes
    assert await scheduler.tick() is None
    assert attempted == ["Reminder: call the dentist"]
    assert sip.calls == []
    assert memory.list_pending_reminders() == []


async def test_dm_reminder_falls_back_to_call_when_send_dm_is_not_configured(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30", channel="dm")
    sip = FakeSip(registered=False)
    scheduler, sip, brain, _ = make_scheduler(tmp_path, sip=sip)  # no send_dm callback

    # The fallback is a normal call, so the usual SIP guard still applies.
    assert await scheduler.tick() is None
    assert sip.calls == [] and brain.calls == []
    assert len(memory.list_pending_reminders()) == 1

    sip.registered = True
    assert await scheduler.tick() == "take your medicine"
    assert sip.calls == [(
        "sip:owner@sip.linphone.org",
        "Hey Owner, just a quick nudge about your medicine.",
        "take your medicine",
    )]
    assert memory.list_pending_reminders() == []


async def test_call_reminder_still_calls_when_send_dm_is_configured(tmp_path):
    memory.save_reminder("take your medicine", "2026-12-29T21:30", channel="call")
    sent: list[str] = []

    async def send_dm(text: str) -> bool:
        sent.append(text)
        return True

    sip = FakeSip(registered=False, call_active=True)
    scheduler, sip, brain, _ = make_scheduler(tmp_path, sip=sip, send_dm=send_dm)

    # A call reminder keeps the existing guard behaviour and never uses the DM callback.
    assert await scheduler.tick() is None
    assert sent == [] and sip.calls == []

    sip.registered, sip.call_active = True, False
    assert await scheduler.tick() == "take your medicine"
    assert sent == []
    assert len(sip.calls) == 1


def test_pkt_now_iso_converts_to_pakistan_time():
    assert pkt_now_iso(datetime(2026, 12, 29, 16, 30, tzinfo=timezone.utc)) == "2026-12-29T21:30:00+05:00"
    assert pkt_now_iso(pkt(2026, 12, 29, 21, 30)) == "2026-12-29T21:30:00+05:00"
    assert pkt_now_iso(datetime(2026, 12, 29, 21, 30)) == "2026-12-30T02:30:00+05:00"  # naive is treated as UTC
    assert REMINDER_POLL_SECONDS == 30.0
