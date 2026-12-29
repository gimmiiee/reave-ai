"""Google Calendar tools for JARVIS: list a day's events and add new events.

Authenticates with a Google Service Account (no OAuth browser flow, ideal for a headless phone
agent). Configuration comes from two environment variables:

    GOOGLE_CALENDAR_CREDENTIALS_JSON   the service-account key JSON itself (one line), or a path
                                       to the downloaded key file
    GOOGLE_CALENDAR_ID                 the calendar to use, e.g. the service account's own
                                       address or a calendar shared with it ("Make changes to events")

Every public function returns short plain text and never raises: if the calendar is not set up yet
the caller simply hears that it is not connected yet. All times are Pakistan time (Asia/Karachi).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("jarvis.calendar")

CALENDAR_TIMEZONE = "Asia/Karachi"

try:  # tzdata is present on Linux images; fall back to the fixed PKT offset (no DST) on Windows
    from zoneinfo import ZoneInfo

    PKT: timezone | ZoneInfo = ZoneInfo(CALENDAR_TIMEZONE)
except Exception:  # pragma: no cover - only when no tz database is installed
    PKT = timezone(timedelta(hours=5), "PKT")

SCOPES = ("https://www.googleapis.com/auth/calendar",)

DEFAULT_DURATION_MINUTES = 30
MIN_DURATION_MINUTES = 5
MAX_DURATION_MINUTES = 1440
MAX_LISTED_EVENTS = 5
MAX_EVENTS_FETCHED = 50
MAX_TITLE_CHARS = 200

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

NOT_CONFIGURED_MESSAGE = (
    "Google Calendar isn't connected yet, sir. Add GOOGLE_CALENDAR_CREDENTIALS_JSON and "
    "GOOGLE_CALENDAR_ID to the settings and I shall manage your schedule."
)
INVALID_CONFIG_MESSAGE = (
    "Google Calendar credentials look incomplete, sir. Check GOOGLE_CALENDAR_CREDENTIALS_JSON "
    "and GOOGLE_CALENDAR_ID."
)
CALENDAR_ERROR_MESSAGE = "I couldn't reach your Google Calendar just now, sir. Please try again in a moment."
INVALID_DATE_MESSAGE = "I couldn't read that date, sir. Use the format YYYY-MM-DD, for example 2026-12-30."
INVALID_START_MESSAGE = (
    "I couldn't read that start time, sir. Use ISO format such as 2026-12-30T15:00 for Pakistan time."
)
MISSING_TITLE_MESSAGE = "I need a title for the event, sir."
MISSING_START_MESSAGE = (
    "I need a start date and time for the event, sir, for example 2026-12-30T15:00."
)


# --------------------------------------------------------------------------- tiny formatting helpers
def _clock_time(moment: datetime) -> str:
    hour = moment.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{moment.strftime('%M %p')}"


def _day_label(day: date) -> str:
    return f"{day.strftime('%A')}, {day.day} {day.strftime('%B %Y')}"


def _pretty_moment(moment: datetime) -> str:
    return f"{_day_label(moment.date())} at {_clock_time(moment)}"


# --------------------------------------------------------------------------- configuration
def _load_config() -> tuple[tuple[dict, str] | None, str | None]:
    """Return ((service_account_info, calendar_id), None) or (None, short_problem_message)."""
    raw = os.environ.get("GOOGLE_CALENDAR_CREDENTIALS_JSON", "").strip()
    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID", "").strip()
    if not raw or not calendar_id:
        return None, NOT_CONFIGURED_MESSAGE

    # Accept either the JSON itself (possibly quoted for .env files) or a path to the key file.
    if not raw.startswith("{"):
        candidate = Path(raw.strip('"').strip("'"))
        try:
            if candidate.is_file():
                raw = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    try:
        info = json.loads(raw)
    except ValueError:
        return None, INVALID_CONFIG_MESSAGE
    if not isinstance(info, dict) or not info.get("client_email") or not info.get("private_key"):
        return None, INVALID_CONFIG_MESSAGE
    return (info, calendar_id), None


def _build_service(credentials_info: dict):
    """Create the Calendar API client. Imported lazily so missing packages surface as a tool error."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    credentials = service_account.Credentials.from_service_account_info(credentials_info, scopes=list(SCOPES))
    return build("calendar", "v3", credentials=credentials, cache_discovery=False)


# --------------------------------------------------------------------------- argument parsing
def _parse_day(date_str: str | None) -> tuple[date | None, str | None]:
    if date_str is None or not str(date_str).strip():
        return datetime.now(PKT).date(), None
    raw = str(date_str).strip()
    if not DATE_PATTERN.match(raw):
        return None, INVALID_DATE_MESSAGE
    try:
        return date.fromisoformat(raw), None
    except ValueError:
        return None, INVALID_DATE_MESSAGE


def _parse_start(start_iso: str) -> tuple[datetime | None, str | None]:
    raw = str(start_iso or "").strip()
    if not raw:
        return None, MISSING_START_MESSAGE
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, INVALID_START_MESSAGE
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=PKT)
    return moment.astimezone(PKT), None


def _clean_duration(value: object) -> int:
    try:
        minutes = int(float(value if value is not None else DEFAULT_DURATION_MINUTES))
    except (TypeError, ValueError):
        return DEFAULT_DURATION_MINUTES
    if minutes <= 0:
        return DEFAULT_DURATION_MINUTES
    return max(MIN_DURATION_MINUTES, min(minutes, MAX_DURATION_MINUTES))


def _clean_title(title: object) -> str:
    text = " ".join(str(title or "").split())
    if len(text) > MAX_TITLE_CHARS:
        text = text[: MAX_TITLE_CHARS - 3].rstrip() + "..."
    return text


# --------------------------------------------------------------------------- summary formatting
def _event_start_text(event: dict) -> str:
    start = event.get("start") if isinstance(event.get("start"), dict) else {}
    raw = start.get("dateTime")
    if raw:
        try:
            moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return "at an unknown time"
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=PKT)
        return f"at {_clock_time(moment.astimezone(PKT))}"
    if start.get("date"):
        return "all day"
    return "at an unknown time"


def _summarize_events(day: date, events: list[dict]) -> str:
    """One or two plain sentences: event titles and start times only."""
    heading = _day_label(day)
    if not events:
        return f"You have nothing on your calendar for {heading}."
    described: list[str] = []
    for event in events:
        title = " ".join(str(event.get("summary") or "Untitled event").split()) or "Untitled event"
        start = _event_start_text(event)
        described.append(f"{title} all day" if start == "all day" else f"{title} {start}")
    shown = described[:MAX_LISTED_EVENTS]
    extra = len(described) - len(shown)
    if extra > 0:
        listing = ", ".join(shown) + f", and {extra} more"
    elif len(shown) == 1:
        listing = shown[0]
    else:
        listing = ", ".join(shown[:-1]) + f", and {shown[-1]}"
    count = len(described)
    noun = "event" if count == 1 else "events"
    return f"You have {count} {noun} on {heading}: {listing}."


def _fetch_events(service, calendar_id: str, start_of_day: datetime, end_of_day: datetime) -> list[dict]:
    response = (
        service.events()
        .list(
            calendarId=calendar_id,
            timeMin=start_of_day.isoformat(),
            timeMax=end_of_day.isoformat(),
            timeZone=CALENDAR_TIMEZONE,
            singleEvents=True,
            orderBy="startTime",
            maxResults=MAX_EVENTS_FETCHED,
        )
        .execute()
    )
    items = response.get("items") if isinstance(response, dict) else None
    return [item for item in (items or []) if isinstance(item, dict)]


# --------------------------------------------------------------------------- public tools
def list_calendar_events(date_str: str | None = None) -> str:
    """Summarise one day's Google Calendar events (titles and start times only).

    date_str is YYYY-MM-DD in Pakistan time; None or empty means today in PKT. Never raises;
    returns a short spoken-style sentence.
    """
    day, problem = _parse_day(date_str)
    if problem or day is None:
        return problem or INVALID_DATE_MESSAGE
    config, problem = _load_config()
    if problem or config is None:
        return problem or NOT_CONFIGURED_MESSAGE
    credentials_info, calendar_id = config
    try:
        service = _build_service(credentials_info)
        start_of_day = datetime(day.year, day.month, day.day, tzinfo=PKT)
        events = _fetch_events(service, calendar_id, start_of_day, start_of_day + timedelta(days=1))
        return _summarize_events(day, events)
    except Exception as exc:  # network, auth, API and library errors all become one short apology
        logger.warning("list_calendar_events failed (%s): %s", exc.__class__.__name__, exc)
        return CALENDAR_ERROR_MESSAGE


def create_calendar_event(title: str, start_iso: str, duration_minutes: int = 30) -> str:
    """Add an event to Google Calendar starting at start_iso (Asia/Karachi) and return a short confirmation.

    start_iso is ISO 8601; a value without an offset is taken as Pakistan time. Never raises.
    """
    clean_title = _clean_title(title)
    if not clean_title:
        return MISSING_TITLE_MESSAGE
    start, problem = _parse_start(start_iso)
    if problem or start is None:
        return problem or INVALID_START_MESSAGE
    minutes = _clean_duration(duration_minutes)
    config, problem = _load_config()
    if problem or config is None:
        return problem or NOT_CONFIGURED_MESSAGE
    credentials_info, calendar_id = config

    end = start + timedelta(minutes=minutes)
    body = {
        "summary": clean_title,
        "start": {"dateTime": start.isoformat(), "timeZone": CALENDAR_TIMEZONE},
        "end": {"dateTime": end.isoformat(), "timeZone": CALENDAR_TIMEZONE},
    }
    try:
        service = _build_service(credentials_info)
        service.events().insert(calendarId=calendar_id, body=body).execute()
    except Exception as exc:
        logger.warning("create_calendar_event failed (%s): %s", exc.__class__.__name__, exc)
        return CALENDAR_ERROR_MESSAGE
    return f"Done, sir. I've added {clean_title} to your calendar for {_pretty_moment(start)}, lasting {minutes} minutes."
