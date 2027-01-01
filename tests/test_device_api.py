from __future__ import annotations

from concurrent.futures import Future

import pytest
from fastapi.testclient import TestClient

from app.devices import DeviceHub
from app.server import create_app
from conftest import make_settings

TOKEN = "device-token-123456"


def make_client(token: str = TOKEN, hub: DeviceHub | None = None) -> tuple[TestClient, DeviceHub]:
    settings = make_settings(DEVICE_TOKEN=token)
    device_hub = hub if hub is not None else DeviceHub(token=token)
    app = create_app(settings=settings, client=None, device_hub=device_hub)
    return TestClient(app), device_hub


def test_device_routes_are_disabled_without_token():
    client, _ = make_client(token="")
    for method, path, kwargs in (
        ("get", "/device/poll", {"headers": {"X-Device-Token": TOKEN}}),
        ("post", "/device/result", {"headers": {"X-Device-Token": TOKEN}, "json": {"id": "x", "ok": True}}),
    ):
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 403
        assert response.json()["error"] == "device_disabled"


@pytest.mark.parametrize("headers", [{}, {"X-Device-Token": "wrong"}, {"X-Device-Token": ""}, {"X-Device-Token": TOKEN + "x"}])
def test_device_poll_and_result_require_valid_token(headers):
    client, _ = make_client()
    response = client.get("/device/poll", params={"wait": 0.01}, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"
    response = client.post("/device/result", json={"id": "x", "ok": True}, headers=headers)
    assert response.status_code == 401
    assert TOKEN not in response.text


def test_device_poll_accepts_bearer_token_and_empty_timeout():
    client, _ = make_client()
    response = client.get("/device/poll", params={"wait": 0.02}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "command": None}
    assert TOKEN not in response.text


def test_device_poll_returns_queued_command():
    client, hub = make_client()
    hub._queue("phone").put_nowait({"id": "abc123", "type": "play", "url": "https://music.youtube.com/watch?v=x"})
    response = client.get("/device/poll", params={"device": "phone", "wait": 0.05}, headers={"X-Device-Token": TOKEN})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["command"] == {"id": "abc123", "type": "play", "url": "https://music.youtube.com/watch?v=x"}
    assert hub.is_online("phone") is True


def test_device_result_delivers_report_to_waiter():
    client, hub = make_client()
    waiter: Future = Future()
    hub._waiters["cmd-1"] = waiter
    response = client.post(
        "/device/result",
        json={"id": "cmd-1", "ok": True, "detail": "opened"},
        headers={"X-Device-Token": TOKEN},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "accepted": True}
    assert waiter.result(timeout=0) == {"ok": True, "detail": "opened"}


def test_device_result_unknown_id_is_not_accepted():
    client, _ = make_client()
    response = client.post(
        "/device/result",
        json={"id": "missing", "ok": False, "detail": "nope"},
        headers={"X-Device-Token": TOKEN},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "accepted": False}


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2, 3]", b"text", b""])
def test_device_result_rejects_invalid_payload(raw):
    client, _ = make_client()
    response = client.post(
        "/device/result",
        content=raw,
        headers={"X-Device-Token": TOKEN, "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_payload"


def test_create_app_builds_hub_from_settings_token():
    settings = make_settings(DEVICE_TOKEN=TOKEN)
    app = create_app(settings=settings, client=None)
    assert app.state.device_hub.enabled is True
    assert app.state.device_hub.token == TOKEN
    assert TOKEN not in settings.describe()
    assert "device_bridge=configured" in settings.describe()
    assert "device_bridge=not configured" in make_settings().describe()


def test_settings_device_token_defaults_blank():
    settings = make_settings()
    assert settings.device_token == ""
    assert settings.device_enabled is False
