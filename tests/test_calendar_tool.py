from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import calendar_tool as cal

PKT = timezone(timedelta(hours=5))
CALENDAR_ID = "family@group.calendar.google.com"
CREDS_JSON = (
    '{"type": "service_account", "client_email": "jarvis@proj.iam.gserviceaccount.com", '
    '"private_key": "fake-key", "project_id": "proj"}'
)


class FakeRequest:
    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error

    def execute(self):
        if self._error is not None:
            raise self._error
        return self._result


class FakeEventsResource:
    def __init__(self, service):
        self._service = service

    def list(self, **kwargs):
        self._service.list_calls.append(kwargs)
        return FakeRequest(result=self._service.list_result, error=self._service.list_error)

    def insert(self, **kwargs):
        self._service.insert_calls.append(kwargs)
        return FakeRequest(result=self._service.insert_result, error=self._service.insert_error)


class FakeService:
    def __init__(self, list_result=None, list_error=None, insert_result=None, insert_error=None):
        self.list_result = list_result if list_result is not None else {"items": []}
        self.list_error = list_error
        self.insert_result = insert_result if insert_result is not None else {"id": "evt_1"}
        self.insert_error = insert_error
        self.list_calls = []
        self.insert_calls = []

    def events(self):
        return FakeEventsResource(self)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_ID", CALENDAR_ID)
    monkeypatch.setenv("GOOGLE_CALENDAR_CREDENTIALS_JSON", CREDS_JSON)
    return CALENDAR_ID


@pytest.fixture
def fake_build(monkeypatch):
    state = {"service": FakeService(), "credentials_seen": []}

    def build(credentials_info):
        state["credentials_seen"].append(credentials_info)
        return state["service"]

    monkeypatch.setattr(cal, "_build_service", build)
    return state


def event(summary, start_time=None, all_day=None):
    data = {"summary": summary}
    if all_day is not None:
        data["start"] = {"date": all_day}
    else:
        data["start"] = {"dateTime": start_time}
    return data


# --------------------------------------------------------------------------- listing
def test_list_events_defaults_to_today_in_pkt(configured, fake_build):
    fake_build["service"].list_result = {"items": [event("Morning standup", "2026-12-29T09:00:00+05:00")]}
    text = cal.list_calendar_events()
    call = fake_build["service"].list_calls[0]
    assert call["calendarId"] == CALENDAR_ID
    assert call["timeZone"] == "Asia/Karachi"
    assert call["singleEvents"] is True and call["orderBy"] == "startTime"
    start = datetime.fromisoformat(call["timeMin"])
    end = datetime.fromisoformat(call["timeMax"])
    assert start.utcoffset() == timedelta(hours=5)
    assert (start.hour, start.minute, start.second) == (0, 0, 0)
    assert end - start == timedelta(days=1)
    assert start.date() == datetime.now(PKT).date()
    label = start.strftime("%A") + f", {start.day} " + start.strftime("%B %Y")
    assert text == f"You have 1 event on {label}: Morning standup at 9:00 AM."


def test_list_events_for_a_given_date_summarises_titles_and_times(configured, fake_build):
    fake_build["service"].list_result = {
        "items": [
            event("Team standup", "2026-12-30T09:00:00+05:00"),
            event("Lunch with Sara", "2026-12-30T13:00:00+05:00"),
            event("Dentist", "2026-12-30T16:30:00+05:00"),
        ]
    }
    text = cal.list_calendar_events("2026-12-30")
    assert text == (
        "You have 3 events on Wednesday, 30 December 2026: "
        "Team standup at 9:00 AM, Lunch with Sara at 1:00 PM, and Dentist at 4:30 PM."
    )
    call = fake_build["service"].list_calls[0]
    assert call["timeMin"] == "2026-12-30T00:00:00+05:00"
    assert call["timeMax"] == "2026-12-31T00:00:00+05:00"
    assert call["maxResults"] == cal.MAX_EVENTS_FETCHED
    assert fake_build["credentials_seen"][0]["client_email"] == "jarvis@proj.iam.gserviceaccount.com"


def test_list_events_empty_day(configured, fake_build):
    assert cal.list_calendar_events("2026-12-30") == (
        "You have nothing on your calendar for Wednesday, 30 December 2026."
    )


def test_list_events_converts_utc_to_pkt_and_handles_all_day(configured, fake_build):
    fake_build["service"].list_result = {
        "items": [
            event("Early call", "2026-12-30T04:00:00Z"),   # 9:00 AM PKT
            event("Eid break", all_day="2026-12-30"),
        ]
    }
    text = cal.list_calendar_events("2026-12-30")
    assert text == (
        "You have 2 events on Wednesday, 30 December 2026: "
        "Early call at 9:00 AM, and Eid break all day."
    )


def test_list_events_caps_long_days(configured, fake_build):
    fake_build["service"].list_result = {
        "items": [event(f"Meeting {index}", f"2026-12-30T{8 + index:02d}:00:00+05:00") for index in range(7)]
    }
    text = cal.list_calendar_events("2026-12-30")
    assert text.startswith("You have 7 events on Wednesday, 30 December 2026: Meeting 0 at 8:00 AM,")
    assert text.endswith("Meeting 4 at 12:00 PM, and 2 more.")
    assert "Meeting 5" not in text


def test_list_events_rejects_bad_dates_without_calling_google(configured, monkeypatch):
    def should_not_build(_info):
        raise AssertionError("Google should not be contacted for an invalid date")

    monkeypatch.setattr(cal, "_build_service", should_not_build)
    assert cal.list_calendar_events("tomorrow") == cal.INVALID_DATE_MESSAGE
    assert cal.list_calendar_events("2026-13-01") == cal.INVALID_DATE_MESSAGE
    assert cal.list_calendar_events("30-12-2026") == cal.INVALID_DATE_MESSAGE


def test_list_events_wraps_api_failures(configured, fake_build):
    fake_build["service"].list_error = RuntimeError("quota exceeded")
    assert cal.list_calendar_events("2026-12-30") == cal.CALENDAR_ERROR_MESSAGE

    def exploding(_info):
        raise ConnectionError("no route to host")

    import app.calendar_tool as module

    module._build_service, saved = exploding, module._build_service
    try:
        assert cal.list_calendar_events("2026-12-30") == cal.CALENDAR_ERROR_MESSAGE
    finally:
        module._build_service = saved


# --------------------------------------------------------------------------- configuration
def test_not_configured_returns_short_message(monkeypatch):
    monkeypatch.delenv("GOOGLE_CALENDAR_CREDENTIALS_JSON", raising=False)
    monkeypatch.delenv("GOOGLE_CALENDAR_ID", raising=False)
    assert cal.list_calendar_events("2026-12-30") == cal.NOT_CONFIGURED_MESSAGE
    assert cal.create_calendar_event("Dentist", "2026-12-30T15:00") == cal.NOT_CONFIGURED_MESSAGE
    assert "isn't connected yet" in cal.NOT_CONFIGURED_MESSAGE

    monkeypatch.setenv("GOOGLE_CALENDAR_ID", CALENDAR_ID)
    assert "isn't connected yet" in cal.list_calendar_events("2026-12-30")
    monkeypatch.delenv("GOOGLE_CALENDAR_ID")
    monkeypatch.setenv("GOOGLE_CALENDAR_CREDENTIALS_JSON", CREDS_JSON)
    assert "isn't connected yet" in cal.list_calendar_events("2026-12-30")


def test_invalid_credentials_json_returns_short_message(monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_ID", CALENDAR_ID)
    for bad in ("not json at all", "[]", '{"type": "service_account"}', '{"client_email": "x@y"}'):
        monkeypatch.setenv("GOOGLE_CALENDAR_CREDENTIALS_JSON", bad)
        assert cal.list_calendar_events("2026-12-30") == cal.INVALID_CONFIG_MESSAGE
        assert cal.create_calendar_event("X", "2026-12-30T15:00") == cal.INVALID_CONFIG_MESSAGE


def test_credentials_can_point_to_a_key_file(tmp_path, monkeypatch, fake_build):
    key_file = tmp_path / "service-account.json"
    key_file.write_text(CREDS_JSON, encoding="utf-8")
    monkeypatch.setenv("GOOGLE_CALENDAR_ID", CALENDAR_ID)
    monkeypatch.setenv("GOOGLE_CALENDAR_CREDENTIALS_JSON", str(key_file))
    assert cal.list_calendar_events("2026-12-30").startswith("You have nothing on your calendar")
    assert fake_build["credentials_seen"][0]["project_id"] == "proj"


# --------------------------------------------------------------------------- creating events
def test_create_event_builds_pkt_event_and_confirms(configured, fake_build):
    text = cal.create_calendar_event("Dentist appointment", "2026-12-30T15:00", 45)
    assert text == (
        "Done, sir. I've added Dentist appointment to your calendar for "
        "Wednesday, 30 December 2026 at 3:00 PM, lasting 45 minutes."
    )
    call = fake_build["service"].insert_calls[0]
    assert call["calendarId"] == CALENDAR_ID
    assert call["body"] == {
        "summary": "Dentist appointment",
        "start": {"dateTime": "2026-12-30T15:00:00+05:00", "timeZone": "Asia/Karachi"},
        "end": {"dateTime": "2026-12-30T15:45:00+05:00", "timeZone": "Asia/Karachi"},
    }


def test_create_event_defaults_and_duration_clamping(configured, fake_build):
    cal.create_calendar_event("  Team   sync  ", "2026-12-30T09:30")
    body = fake_build["service"].insert_calls[-1]["body"]
    assert body["summary"] == "Team sync"
    assert body["start"]["dateTime"] == "2026-12-30T09:30:00+05:00"
    assert body["end"]["dateTime"] == "2026-12-30T10:00:00+05:00"  # 30 minute default

    cal.create_calendar_event("Quick call", "2026-12-30T09:30", 1)  # below minimum -> 5
    assert fake_build["service"].insert_calls[-1]["body"]["end"]["dateTime"] == "2026-12-30T09:35:00+05:00"

    cal.create_calendar_event("Marathon", "2026-12-30T09:00", 5000)  # above maximum -> 1440
    assert fake_build["service"].insert_calls[-1]["body"]["end"]["dateTime"] == "2026-12-31T09:00:00+05:00"

    cal.create_calendar_event("String duration", "2026-12-30T09:00", "60")  # model sends string
    assert fake_build["service"].insert_calls[-1]["body"]["end"]["dateTime"] == "2026-12-30T10:00:00+05:00"

    cal.create_calendar_event("Bad duration", "2026-12-30T09:00", -15)  # nonsense -> default 30
    assert fake_build["service"].insert_calls[-1]["body"]["end"]["dateTime"] == "2026-12-30T09:30:00+05:00"


def test_create_event_converts_other_offsets_to_pkt(configured, fake_build):
    cal.create_calendar_event("Call with London", "2026-12-30T10:00:00Z")  # 3:00 PM PKT
    body = fake_build["service"].insert_calls[-1]["body"]
    assert body["start"] == {"dateTime": "2026-12-30T15:00:00+05:00", "timeZone": "Asia/Karachi"}
    cal.create_calendar_event("Explicit offset", "2026-12-30T15:00:00+05:00")
    assert fake_build["service"].insert_calls[-1]["body"]["start"]["dateTime"] == "2026-12-30T15:00:00+05:00"


def test_create_event_validation_never_calls_google(configured, monkeypatch):
    def should_not_build(_info):
        raise AssertionError("Google should not be contacted for invalid input")

    monkeypatch.setattr(cal, "_build_service", should_not_build)
    assert cal.create_calendar_event("", "2026-12-30T15:00") == cal.MISSING_TITLE_MESSAGE
    assert cal.create_calendar_event("   ", "2026-12-30T15:00") == cal.MISSING_TITLE_MESSAGE
    assert cal.create_calendar_event("Dentist", "") == cal.MISSING_START_MESSAGE
    assert cal.create_calendar_event("Dentist", "tomorrow at three") == cal.INVALID_START_MESSAGE
    assert cal.create_calendar_event("Dentist", "2026-12-30T25:99") == cal.INVALID_START_MESSAGE


def test_create_event_truncates_long_titles(configured, fake_build):
    long_title = "x" * 400
    cal.create_calendar_event("  " + long_title + "  ", "2026-12-30T15:00")
    body = fake_build["service"].insert_calls[-1]["body"]
    assert len(body["summary"]) == cal.MAX_TITLE_CHARS
    assert body["summary"].endswith("...")


def test_create_event_wraps_api_failures(configured, fake_build):
    fake_build["service"].insert_error = RuntimeError("forbidden")
    assert cal.create_calendar_event("Dentist", "2026-12-30T15:00") == cal.CALENDAR_ERROR_MESSAGE
