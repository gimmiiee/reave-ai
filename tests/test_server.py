from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.server import MAX_MESSAGE_CHARS, create_app
from conftest import make_settings

SECRET = "trigger-secret"


class SipError(RuntimeError):
    """Same class name as app.sip_client.SipError (which needs pjsua2 to import)."""


class FakeSip:
    def __init__(self, registered: bool = True, active: bool = False, error: Exception | None = None) -> None:
        self.registered = registered
        self.call_active = active
        self.call_direction = "outbound" if active else ""
        self.registration = {"code": 200 if registered else 0, "reason": "OK" if registered else "", "expiration": 300 if registered else 0}
        self.error = error
        self.placed: list[tuple[str, str]] = []

    def place_call(self, uri: str, message: str = "") -> None:
        if self.error is not None:
            raise self.error
        self.placed.append((uri, message))


def make_client(sip: FakeSip | None, **overrides) -> TestClient:
    settings = make_settings(TRIGGER_SECRET=SECRET, **overrides)
    return TestClient(create_app(settings=settings, client=sip))


def test_health_reports_registration_without_secrets():
    sip = FakeSip(registered=True)
    client = make_client(sip)
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["status"] == "ok"
    assert body["sip_registered"] is True
    assert body["call_active"] is False
    assert body["registration"]["code"] == 200
    text = response.text
    assert SECRET not in text and "jarvis_test" not in text and "secret-pass" not in text


def test_health_when_waiting_for_registration():
    client = make_client(FakeSip(registered=False))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "waiting_for_registration"
    assert response.json()["sip_registered"] is False


def test_health_without_client_is_503():
    client = make_client(None)
    assert client.get("/health").status_code == 503


@pytest.mark.parametrize("headers", [{}, {"X-Trigger-Secret": "wrong"}, {"X-Trigger-Secret": ""}, {"X-Trigger-Secret": SECRET + "x"}])
def test_call_requires_valid_secret(headers):
    sip = FakeSip()
    client = make_client(sip)
    response = client.post("/call", json={"message": "Hello sir"}, headers=headers)
    assert response.status_code == 401
    assert response.json()["ok"] is False
    assert sip.placed == []


def test_call_places_outbound_call_with_message():
    sip = FakeSip()
    client = make_client(sip)
    response = client.post("/call", json={"message": "  Sir, you have a new email.  "}, headers={"X-Trigger-Secret": SECRET})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["status"] == "ringing"
    assert body["calling"] == "sip:owner@sip.linphone.org"
    assert sip.placed == [("sip:owner@sip.linphone.org", "Sir, you have a new email.")]


def test_call_rejects_empty_and_missing_message():
    sip = FakeSip()
    client = make_client(sip)
    headers = {"X-Trigger-Secret": SECRET}
    for payload in ({"message": ""}, {"message": "   "}, {}):
        response = client.post("/call", json=payload, headers=headers)
        assert response.status_code == 400
        assert response.json()["error"] == "empty_message"
    assert sip.placed == []


def test_call_rejects_overlong_message():
    sip = FakeSip()
    client = make_client(sip)
    response = client.post("/call", json={"message": "x" * (MAX_MESSAGE_CHARS + 1)}, headers={"X-Trigger-Secret": SECRET})
    assert response.status_code == 400
    assert response.json()["error"] == "message_too_long"
    assert sip.placed == []


def test_call_returns_503_when_not_registered():
    sip = FakeSip(registered=False)
    client = make_client(sip)
    response = client.post("/call", json={"message": "Hello"}, headers={"X-Trigger-Secret": SECRET})
    assert response.status_code == 503
    assert response.json()["error"] == "not_registered"
    assert sip.placed == []


def test_call_returns_409_when_busy():
    sip = FakeSip(error=SipError("Another call is already in progress."))
    client = make_client(sip)
    response = client.post("/call", json={"message": "Hello"}, headers={"X-Trigger-Secret": SECRET})
    assert response.status_code == 409
    assert response.json()["error"] == "busy"


def test_call_returns_503_when_sip_client_is_not_running():
    sip = FakeSip(error=SipError("The SIP client is not running."))
    client = make_client(sip)
    response = client.post("/call", json={"message": "Hello"}, headers={"X-Trigger-Secret": SECRET})
    assert response.status_code == 503
    assert response.json()["error"] == "unavailable"


def test_openapi_and_docs_are_disabled():
    client = make_client(FakeSip())
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
