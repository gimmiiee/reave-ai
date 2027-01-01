"""Proactive reminders: a light asyncio loop that turns due reminders into natural outbound calls.

Every 30 seconds the scheduler asks SQLite for due, not-yet-done reminders (Pakistan time). When one
is due, the line is free and SIP is registered, the reminder is marked done FIRST (so it can never
double-call), Groq writes a short casual opener from the reminder message and the current PKT time,
and an outbound SIP call is placed to TARGET_SIP_URI. When the caller answers, CallSession speaks
that opener through Fish Audio and keeps listening for replies ("snooze it 10 minutes", "got it").

If a call is already active or SIP is still registering, the tick is skipped and the due reminder
stays pending for the next tick.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from . import memory
from .brain import reminder_fallback_opener
from .config import DEFAULT_TARGET_SIP_URI

logger = logging.getLogger("jarvis.reminders")

REMINDER_POLL_SECONDS = 30.0


def pkt_now_iso(now: datetime | None = None) -> str:
    """Return the current (or given) moment as an ISO 8601 timestamp in Pakistan time."""
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(memory.PKT).isoformat(timespec="seconds")


class ReminderScheduler:
    """Checks for due reminders every 30 s and calls the caller with an LLM-written opener."""

    def __init__(
        self,
        *,
        settings: Any,
        sip: Any,
        brain: Any,
        send_dm: Callable[[str], Awaitable[Any]] | None = None,
        interval: float = REMINDER_POLL_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._sip = sip
        self._brain = brain
        # Optional bound coroutine (e.g. InstagramWebhook.send_message with the owner's ID) that
        # delivers "Reminder: ..." as a DM. Without it, DM reminders fall back to an outbound call.
        self._send_dm = send_dm
        self.interval = max(0.05, float(interval))
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._task: asyncio.Task | None = None
        self._stopping = False

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the background loop on the running event loop (idempotent)."""
        if self.running:
            return
        self._stopping = False
        self._task = asyncio.create_task(self.run(), name="jarvis-reminders")

    async def stop(self) -> None:
        """Stop the background loop and wait for it to finish."""
        self._stopping = True
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def run(self) -> None:
        logger.info("Reminder scheduler started (checking every %g s)", self.interval)
        while not self._stopping:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - tick() already guards; keep the loop alive regardless
                logger.exception("Reminder check failed; will try again on the next tick")
            try:
                await asyncio.sleep(self.interval)
            except asyncio.CancelledError:
                return

    async def tick(self) -> str | None:
        """Check once for due reminders. Returns the dispatched reminder's message, or None."""
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now_iso = pkt_now_iso(now)
        try:
            due = await asyncio.to_thread(memory.get_due_reminders, now_iso)
        except Exception as exc:
            logger.warning("Could not read due reminders (%s): %s", exc.__class__.__name__, exc)
            return None
        if not due:
            return None

        reminder = due[0]
        reminder_id = reminder["id"]
        message = str(reminder.get("message") or "").strip()
        channel = memory.normalize_reminder_channel(reminder.get("channel", "call"))
        # A DM is delivered over the Instagram Graph API, so it needs neither a free line nor SIP.
        # Without a configured DM sender, fall through to the normal call path so nothing is lost.
        send_dm = self._send_dm if channel == "dm" else None

        if send_dm is None:
            if bool(getattr(self._sip, "call_active", False)):
                logger.info("%d reminder(s) due, but a call is active; will retry in %g s", len(due), self.interval)
                return None
            if not bool(getattr(self._sip, "registered", False)):
                logger.info("%d reminder(s) due, but SIP is not registered yet; will retry in %g s", len(due), self.interval)
                return None

        # Mark done BEFORE generating, dialing, or sending: even a slow LLM, a slow Graph call or an
        # overlapping tick can never make this reminder go out twice.
        try:
            marked = await asyncio.to_thread(memory.mark_reminder_done, reminder_id)
        except Exception as exc:
            logger.warning(
                "Could not mark reminder %s done (%s); skipping this tick", reminder_id, exc.__class__.__name__
            )
            return None
        if not marked:
            logger.info("Reminder %s was already handled elsewhere; skipping", reminder_id)
            return None

        if send_dm is not None:
            try:
                sent = await send_dm(f"Reminder: {message}")
            except Exception as exc:
                logger.warning(
                    "Could not send the DM for reminder %s (%s): %s", reminder_id, exc.__class__.__name__, exc
                )
                return None
            if sent is False:
                logger.warning("Could not send the DM for reminder %s; the reminder will not be retried", reminder_id)
                return None
            logger.info("Reminder %s sent as a DM: %s", reminder_id, message[:160])
            return message

        try:
            opener = await self._brain.compose_reminder_opener(message, now=now)
        except Exception as exc:  # it never raises by design, but a reminder call must still go out
            logger.warning("Reminder opener generation failed (%s); using the plain fallback", exc.__class__.__name__)
            opener = reminder_fallback_opener(message)
        opener = " ".join(str(opener or "").split()) or reminder_fallback_opener(message)

        target = str(
            getattr(self._settings, "target_sip_uri", "")
            or getattr(self._settings, "user_sip_uri", "")
            or DEFAULT_TARGET_SIP_URI
        )
        try:
            # The opener is what gets spoken; the original reminder text rides along so the call's
            # conversation history can state exactly what JARVIS is reminding the caller about.
            self._sip.place_call(target, opener, reminder=message)
        except Exception as exc:
            logger.warning(
                "Could not place the call for reminder %s (%s): %s", reminder_id, exc.__class__.__name__, exc
            )
            return None
        logger.info("Reminder %s placed an outbound call to %s: %s", reminder_id, target, opener[:160])
        return message
