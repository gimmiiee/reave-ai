"""OpenAI-compatible tool schemas and executors for JARVIS's live phone calls.

Each executor returns a short plain-text string (never raises) so the model can turn it into a
one or two sentence spoken reply, and a failed tool can never crash a call.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import calendar_tool, email_watcher, memory

logger = logging.getLogger("jarvis.tools")

# Asia/Karachi (PKT) is a fixed UTC+5 offset with no daylight saving, so no tzdata is needed.
PKT = timezone(timedelta(hours=5), "PKT")

MAX_SEARCH_RESULTS = 3
MAX_TITLE_CHARS = 90
MAX_SNIPPET_CHARS = 160
MAX_SEARCH_CHARS = 520
MAX_ECHO_CHARS = 160
MAX_LISTED_REMINDERS = 5
MAX_REMINDER_ECHO_CHARS = 90

INVALID_REMINDER_TIME_MESSAGE = (
    "I couldn't read that reminder time, sir. Use ISO format such as 2026-12-30T21:30 for Pakistan time."
)


# --------------------------------------------------------------------------- helpers
def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: max(1, limit - 3)]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-.") + "..."


# --------------------------------------------------------------------------- executors
def get_current_time(now: datetime | None = None) -> str:
    """Return today's date, day of week and the time in Asia/Karachi (PKT), e.g.
    "Tuesday, 29 December 2026, 4:15 PM PKT". Naive datetimes are treated as UTC."""
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(PKT)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%A')}, {local.day} {local.strftime('%B %Y')}, {hour}:{local.strftime('%M %p')} PKT"


def web_search(query: str) -> str:
    """Search the live web and return up to three compact "Title: snippet" lines. Never raises."""
    text = _clean(query)
    if not text:
        return "Search failed: no search query was given."
    try:
        from ddgs import DDGS

        with DDGS() as ddgs:
            results = ddgs.text(text, backend="auto", max_results=MAX_SEARCH_RESULTS) or []
    except Exception as exc:  # network, rate limit, parser changes: a failed search must not crash a call
        logger.warning("Web search failed (%s): %s", exc.__class__.__name__, exc)
        return f"Web search failed ({exc.__class__.__name__}); tell the caller you could not look it up."

    lines: list[str] = []
    total = 0
    for item in results:
        if len(lines) >= MAX_SEARCH_RESULTS:
            break
        if not isinstance(item, dict):
            continue
        title = _shorten(_clean(item.get("title")), MAX_TITLE_CHARS)
        snippet = _shorten(
            _clean(item.get("body") or item.get("snippet") or item.get("description")), MAX_SNIPPET_CHARS
        )
        if not title and not snippet:
            continue
        line = f"{title}: {snippet}" if title and snippet else (title or snippet)
        if total + len(line) > MAX_SEARCH_CHARS:
            if lines:
                break
            line = _shorten(line, MAX_SEARCH_CHARS)
        lines.append(line)
        total += len(line) + 1
    if not lines:
        return "No search results were found."
    return "\n".join(lines)


def remember_fact(fact: str) -> str:
    """Save a durable fact about the caller to SQLite. Returns a short status line."""
    text = _clean(fact)
    if not text:
        return "Nothing was saved: the fact was empty."
    try:
        memory_id = memory.save_memory(text)
    except Exception as exc:
        logger.warning("Could not save memory (%s): %s", exc.__class__.__name__, exc)
        return "Could not save that to memory right now."
    if memory_id is None:
        return "Nothing was saved: the fact was empty."
    return f"Saved to memory (number {memory_id}): {_shorten(text, MAX_ECHO_CHARS)}"


def forget_fact(keyword: str) -> str:
    """Delete a stored memory by keyword or numeric id. Returns a short status line."""
    value = _clean(keyword)
    if not value:
        return "Nothing was forgotten: no keyword or number was given."
    try:
        removed = memory.delete_memory(value)
    except Exception as exc:
        logger.warning("Could not delete memory (%s): %s", exc.__class__.__name__, exc)
        return "Could not update memory right now."
    if removed <= 0:
        return f"No stored memory matched {value}."
    if removed == 1:
        return "Forgotten."
    return f"Forgot {removed} matching memories."


# --------------------------------------------------------------------------- reminders
def _as_pkt(now: datetime | None = None) -> datetime:
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(PKT)


def _clock_text(moment: datetime) -> str:
    hour = moment.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{moment.strftime('%M %p')}"


def _reminder_day_phrase(day, today) -> str:
    delta = (day - today).days
    if delta == 0:
        return ""
    if delta == 1:
        return "tomorrow"
    suffix = f" {day.year}" if day.year != today.year else ""
    return f"{day.strftime('%A')}, {day.day} {day.strftime('%B')}{suffix}"


def _when_phrase(moment: datetime, current: datetime) -> str:
    if moment <= current:
        return "due now"
    clock = _clock_text(moment)
    day_phrase = _reminder_day_phrase(moment.date(), current.date())
    if not day_phrase:
        return f"today at {clock}"
    if day_phrase == "tomorrow":
        return f"tomorrow at {clock}"
    return f"on {day_phrase} at {clock}"


def set_reminder(
    message: str, trigger_at_iso: str, *, channel: str = "call", now: datetime | None = None
) -> str:
    """Save a reminder for a future PKT time. Returns a short spoken confirmation."""
    text = _shorten(_clean(message), memory.MAX_REMINDER_CHARS)
    if not text:
        return "I need to know what to remind you about, sir."
    raw = str(trigger_at_iso or "").strip()
    if not raw:
        return "I need a time for that reminder, sir, for example 2026-12-30T21:30."
    try:
        trigger = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return INVALID_REMINDER_TIME_MESSAGE
    if trigger.tzinfo is None:
        trigger = trigger.replace(tzinfo=PKT)
    trigger = trigger.astimezone(PKT)
    current = _as_pkt(now)
    if trigger <= current:
        return "That reminder time has already passed, sir. Please give me a time in the future."
    channel = memory.normalize_reminder_channel(channel)
    try:
        reminder_id = memory.save_reminder(text, trigger.isoformat(timespec="seconds"), channel=channel)
    except Exception as exc:
        logger.warning("Could not save reminder (%s): %s", exc.__class__.__name__, exc)
        return "Could not save that reminder right now, sir."
    if reminder_id is None:
        return "Could not save that reminder right now, sir."
    day_phrase = _reminder_day_phrase(trigger.date(), current.date())
    clock = _clock_text(trigger)
    if not day_phrase:
        when = f"at {clock}"
    elif day_phrase == "tomorrow":
        when = f"tomorrow at {clock}"
    else:
        when = f"on {day_phrase} at {clock}"
    verb = "DM" if channel == "dm" else "call"
    return f"I'll {verb} you {when}."


def list_reminders(*, now: datetime | None = None) -> str:
    """Summarise pending reminders as one or two short spoken sentences, soonest first."""
    try:
        pending = memory.list_pending_reminders()
    except Exception as exc:
        logger.warning("Could not read reminders (%s): %s", exc.__class__.__name__, exc)
        return "Could not read your reminders right now, sir."
    if not pending:
        return "You have no upcoming reminders, sir."
    current = _as_pkt(now)
    items: list[str] = []
    for row in pending[:MAX_LISTED_REMINDERS]:
        message = _shorten(_clean(row.get("message")), MAX_REMINDER_ECHO_CHARS)
        try:
            moment = datetime.fromisoformat(str(row.get("trigger_at_iso") or "").replace("Z", "+00:00"))
        except ValueError:
            moment = None
        if moment is None:
            when = "at an unknown time"
        else:
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=PKT)
            when = _when_phrase(moment.astimezone(PKT), current)
        items.append(f"number {row['id']}, {message}, {when}")
    extra = len(pending) - len(items)
    if extra > 0:
        listing = ", ".join(items) + f", and {extra} more"
    elif len(items) == 1:
        listing = items[0]
    else:
        listing = ", ".join(items[:-1]) + f", and {items[-1]}"
    noun = "reminder" if len(pending) == 1 else "reminders"
    return f"You have {len(pending)} {noun}: {listing}."


def cancel_reminder(reminder_id: int) -> str:
    """Delete a pending reminder by its number. Returns a short spoken confirmation."""
    raw = str(reminder_id if reminder_id is not None else "").strip().lstrip("#")
    if not raw.isdigit() or int(raw) <= 0:
        return "Tell me the number of the reminder to cancel, sir."
    rid = int(raw)
    try:
        pending = memory.list_pending_reminders()
        if not any(row["id"] == rid for row in pending):
            return f"I couldn't find a pending reminder with number {rid}, sir."
        removed = memory.delete_reminder(rid)
    except Exception as exc:
        logger.warning("Could not cancel reminder (%s): %s", exc.__class__.__name__, exc)
        return "Could not update your reminders right now, sir."
    if not removed:
        return f"I couldn't find a pending reminder with number {rid}, sir."
    return f"Cancelled reminder number {rid}, sir."


# --------------------------------------------------------------------------- email
def check_emails(mailbox_name: str | None = None) -> str:
    """Check unread email from the last 24 h (all mailboxes, or one) and triage it with Groq.

    Returns a short plain-text status the model can turn into a spoken answer; never raises.
    """
    try:
        return email_watcher.check_emails_text(mailbox_name)
    except Exception as exc:
        logger.warning("Could not check email (%s): %s", exc.__class__.__name__, exc)
        return "Could not check your email right now, sir."


def send_email(
    mailbox_name: str,
    to_address: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> str:
    """Send a new email or reply from a configured mailbox over SMTP_SSL. Never raises."""
    try:
        return email_watcher.send_email_text(mailbox_name, to_address, subject, body, in_reply_to)
    except Exception as exc:
        logger.warning("Could not send email (%s): %s", exc.__class__.__name__, exc)
        return "Could not send that email right now, sir."


# --------------------------------------------------------------------------- schemas
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_current_time",
            "description": "Get the current date, day of the week and time in Pakistan (Asia/Karachi, PKT). Use for any question about today's date, what day it is, or the current time.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the live web for recent events, live facts, prices, sports results or anything you are unsure about. Returns up to three short title-and-snippet results to summarise aloud.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "A short, focused web search query.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember_fact",
            "description": "Save a lasting fact about the caller to long-term memory so it is available on future calls. Use when the caller asks you to remember something or shares a durable detail such as a name, birthday, preference or routine. To change a remembered fact, first call forget_fact on the old value, then call remember_fact with the new value.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "The fact to store as one short, self-contained sentence.",
                    },
                },
                "required": ["fact"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_fact",
            "description": "Delete a stored memory about the caller from long-term memory. Use when the caller asks you to forget something.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "A word or phrase that appears in the fact to forget, or the memory's number.",
                    },
                },
                "required": ["keyword"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_calendar_events",
            "description": "List the events on the caller's Google Calendar for one day (Pakistan time, Asia/Karachi) as a short summary of event titles and start times. Use for any question about the schedule, meetings, appointments or what is on today or on a given date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "The day to check in YYYY-MM-DD format, for example 2026-12-30. Leave empty for today in Pakistan.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_calendar_event",
            "description": "Add a new event to the caller's Google Calendar in Pakistan time (Asia/Karachi). Use when the caller asks to add, schedule or book a meeting, appointment or reminder with a date and time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short title for the event, for example 'Dentist appointment'.",
                    },
                    "start_iso": {
                        "type": "string",
                        "description": "Start date and time in ISO 8601 local Pakistan time (24-hour clock), for example '2026-12-30T15:00' or '2026-12-30T15:00:00+05:00'.",
                    },
                    "duration_minutes": {
                        "type": "integer",
                        "description": "How long the event lasts in minutes. Defaults to 30 when not mentioned.",
                    },
                },
                "required": ["title", "start_iso"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_reminder",
            "description": "Set a proactive reminder. Call this only when the caller explicitly asks for a NEW reminder or explicitly asks to snooze or repeat one; never call it again for a short acknowledgement or confirmation (such as 'ok', 'oki', 'got it', 'thanks', 'cool' or 'done') after a reminder was already set or sent. By default, when it is due, JARVIS calls the caller's phone and reminds them. Pass channel='dm' when the caller asks you to text, DM, or message them back instead (for example 'text me back in 2 mins' or 'DM me at 9'); otherwise use the default channel='call'. The reminder time must be an ISO 8601 timestamp in Pakistan time (Asia/Karachi). If the caller gives a relative time like 'in 5 minutes' or 'tonight at 10', work out the exact date and time from the current Pakistan date and time already given in the system prompt; do not call get_current_time first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "What to remind the caller about, as a short phrase, for example 'take your medicine' or 'call the dentist'.",
                    },
                    "trigger_at_iso": {
                        "type": "string",
                        "description": "When to remind them, in ISO 8601 local Pakistan time (24-hour clock), for example '2026-12-30T21:30' or '2026-12-30T21:30:00+05:00'.",
                    },
                    "channel": {
                        "type": "string",
                        "enum": ["call", "dm"],
                        "description": "How to deliver the reminder when due: 'dm' when the caller asks to text, DM, or message them back; otherwise 'call' (the default) to phone them.",
                    },
                },
                "required": ["message", "trigger_at_iso"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_reminders",
            "description": "List the caller's pending reminders with their numbers and Pakistan times. Use when the caller asks what reminders they have set, when one is due, or before cancelling one.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_reminder",
            "description": "Cancel a pending reminder by its number so JARVIS will not call about it. Use list_reminders first if you are unsure of the number.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reminder_id": {
                        "type": "integer",
                        "description": "The reminder's number from list_reminders (or from when it was set).",
                    },
                },
                "required": ["reminder_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_emails",
            "description": "Check the caller's configured mailboxes for unread emails from the last 24 hours and triage them. Returns only the important messages with the sender and a one-sentence gist, ignoring promotions, newsletters and automated noise. Leave mailbox_name empty to check every mailbox, or pass one mailbox name when the caller names it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "mailbox_name": {
                        "type": "string",
                        "description": "Name of one configured mailbox to check, for example 'Work'. Leave empty to check all mailboxes.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email",
            "description": "Send a new email or a reply from one of the caller's configured mailboxes over SMTP. ONLY call this after verbally confirming the sender mailbox, recipient address, subject and a short summary of the message with the caller and getting their agreement. For a reply to an email JARVIS announced, pass that email's Message-ID as in_reply_to.",
            "parameters": {
                "type": "object",
                "properties": {
                    "mailbox_name": {
                        "type": "string",
                        "description": "Name of the configured mailbox to send from, for example 'Work'.",
                    },
                    "to_address": {
                        "type": "string",
                        "description": "Recipient email address, for example 'ali@example.com'.",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Subject line of the email.",
                    },
                    "body": {
                        "type": "string",
                        "description": "Plain-text body of the email.",
                    },
                    "in_reply_to": {
                        "type": "string",
                        "description": "Message-ID of the email being replied to. Omit or leave empty for a new email.",
                    },
                },
                "required": ["mailbox_name", "to_address", "subject", "body"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_EXECUTORS: dict[str, Callable[..., str]] = {
    "get_current_time": get_current_time,
    "web_search": web_search,
    "remember_fact": remember_fact,
    "forget_fact": forget_fact,
    "list_calendar_events": calendar_tool.list_calendar_events,
    "create_calendar_event": calendar_tool.create_calendar_event,
    "set_reminder": set_reminder,
    "list_reminders": list_reminders,
    "cancel_reminder": cancel_reminder,
    "check_emails": check_emails,
    "send_email": send_email,
}


# --------------------------------------------------------------------------- dispatch
async def run_tool(name: str, arguments: dict | None = None) -> str:
    """Run one local tool on a worker thread (blocking HTTP and SQLite stay off the event loop).

    Only the expected argument is forwarded, so model-supplied extras can never reach memory paths
    or the clock. Always returns short plain text, even for unknown tools or failures.
    """
    args = arguments if isinstance(arguments, dict) else {}
    try:
        if name == "get_current_time":
            return await asyncio.to_thread(get_current_time)
        if name == "web_search":
            return await asyncio.to_thread(web_search, args.get("query", ""))
        if name == "remember_fact":
            return await asyncio.to_thread(remember_fact, args.get("fact", ""))
        if name == "forget_fact":
            return await asyncio.to_thread(forget_fact, args.get("keyword", ""))
        if name == "list_calendar_events":
            date_value = args.get("date") if args.get("date") is not None else args.get("date_str")
            return await asyncio.to_thread(calendar_tool.list_calendar_events, date_value)
        if name == "create_calendar_event":
            return await asyncio.to_thread(
                calendar_tool.create_calendar_event,
                args.get("title", ""),
                args.get("start_iso", ""),
                args.get("duration_minutes", 30),
            )
        if name == "set_reminder":
            return await asyncio.to_thread(
                set_reminder,
                args.get("message", ""),
                args.get("trigger_at_iso", ""),
                channel=args.get("channel", "call"),
            )
        if name == "list_reminders":
            return await asyncio.to_thread(list_reminders)
        if name == "cancel_reminder":
            return await asyncio.to_thread(cancel_reminder, args.get("reminder_id"))
        if name == "check_emails":
            mailbox_name = args.get("mailbox_name")
            return await asyncio.to_thread(check_emails, str(mailbox_name) if mailbox_name else None)
        if name == "send_email":
            return await asyncio.to_thread(
                send_email,
                str(args.get("mailbox_name") or ""),
                str(args.get("to_address") or ""),
                str(args.get("subject") or ""),
                str(args.get("body") or ""),
                str(args.get("in_reply_to") or "") or None,
            )
    except Exception as exc:  # pragma: no cover - executors already catch; belt and braces
        logger.warning("Tool %s failed (%s): %s", name, exc.__class__.__name__, exc)
        return f"The {name} tool failed."
    return f"Unknown tool: {name}."
