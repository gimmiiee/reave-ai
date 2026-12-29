"""OpenAI-compatible tool schemas and executors for JARVIS's live phone calls.

Each executor returns a short plain-text string (never raises) so the model can turn it into a
one or two sentence spoken reply, and a failed tool can never crash a call.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import calendar_tool, memory

logger = logging.getLogger("jarvis.tools")

# Asia/Karachi (PKT) is a fixed UTC+5 offset with no daylight saving, so no tzdata is needed.
PKT = timezone(timedelta(hours=5), "PKT")

MAX_SEARCH_RESULTS = 3
MAX_TITLE_CHARS = 90
MAX_SNIPPET_CHARS = 160
MAX_SEARCH_CHARS = 520
MAX_ECHO_CHARS = 160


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
]

TOOL_EXECUTORS: dict[str, Callable[..., str]] = {
    "get_current_time": get_current_time,
    "web_search": web_search,
    "remember_fact": remember_fact,
    "forget_fact": forget_fact,
    "list_calendar_events": calendar_tool.list_calendar_events,
    "create_calendar_event": calendar_tool.create_calendar_event,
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
    except Exception as exc:  # pragma: no cover - executors already catch; belt and braces
        logger.warning("Tool %s failed (%s): %s", name, exc.__class__.__name__, exc)
        return f"The {name} tool failed."
    return f"Unknown tool: {name}."
