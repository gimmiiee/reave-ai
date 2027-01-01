from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections import deque
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import instagram as instagram_module
from app.brain import BrainError, JarvisBrain
from app.instagram import (
    GROQ_CHAT_COMPLETIONS_URL,
    GUEST_RATE_LIMIT_MAX,
    GUEST_SYSTEM_PROMPT,
    MAX_GUEST_REPLY_CHARS,
    MAX_HISTORY_TURNS,
    MAX_TEXT_CHARS,
    SENDER_ACTIONS,
    SEND_MESSAGES_URL,
    TYPING_PLACEHOLDER_TEXT,
    DirectMessage,
    InstagramWebhook,
    detect_guest_lead,
    guest_reply_text,
    guest_system_prompt,
    outgoing_text,
    parse_direct_messages,
    send_messages_url,
    split_lead_tag,
    verify_signature,
)
from app.server import create_app
from conftest import make_settings

SECRET = "trigger-secret"
IG_TOKEN = "ig-access-token-for-tests"
VERIFY_TOKEN = "ig-verify-token-for-tests"
APP_SECRET = "ig-app-secret-for-tests"
SENDER = "17841400000000001"
OTHER_SENDER = "17841400000000099"
ACCOUNT_ID = "17841400000000000"
BRIDGE_URL = "https://laptop.test/action"
VERIFY_URL = "/webhook/instagram"


@pytest.fixture(autouse=True)
def _clear_optional_instagram_env(monkeypatch):
    """Keep prompt/URL expectations independent of optional values in the developer's shell."""
    monkeypatch.delenv("IG_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("COMPANY_NAME", raising=False)


# --------------------------------------------------------------------------- fakes and helpers
class FakeBrain:
    """Stands in for JarvisBrain.reply; records every (history, user_text) call."""

    def __init__(self, replies: list[str] | None = None, error: Exception | None = None) -> None:
        self.replies = list(replies or [])
        self.error = error
        self.calls: list[tuple[list[dict], str]] = []

    async def reply(self, history, user_text, **kwargs):
        self.calls.append(([dict(item) for item in history], user_text))
        if self.error is not None:
            raise self.error
        if self.replies:
            return self.replies.pop(0)
        return f"Reply to {user_text}, sir."


class FakeGraph:
    """Fake async HTTP client for the Graph API send endpoint."""

    def __init__(self, status_code: int = 200, error: Exception | None = None) -> None:
        self.status_code = status_code
        self.error = error
        self.calls: list[dict] = []

    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": dict(headers or {}), "json": json})
        if self.error is not None:
            raise self.error
        if self.status_code >= 400:
            return httpx.Response(self.status_code, json={"error": {"message": "rejected"}})
        return httpx.Response(200, json={"recipient_id": json["recipient"]["id"], "message_id": "mid.sent"})


class FakeSip:
    def __init__(self) -> None:
        self.registered = True
        self.call_active = False
        self.call_direction = ""
        self.registration = {"code": 200, "reason": "OK", "expiration": 300}
        self.placed: list[tuple[str, str]] = []

    def place_call(self, uri: str, message: str = "") -> None:
        self.placed.append((uri, message))


def make_client(*, brain=None, graph=None, sip=None, **overrides):
    """Build (TestClient, app). Instagram is configured unless an override blanks a token (None)."""
    options = {
        "TRIGGER_SECRET": SECRET,
        "IG_ACCESS_TOKEN": IG_TOKEN,
        "IG_VERIFY_TOKEN": VERIFY_TOKEN,
        # Webhook tests exercise owner mode by default; pass IG_ALLOWED_SENDER_ID=None or ""
        # to leave the allowlist blank (guest/ignored behaviour).
        "IG_ALLOWED_SENDER_ID": SENDER,
    }
    options.update(overrides)
    options = {key: value for key, value in options.items() if value is not None}
    settings = make_settings(**options)
    app = create_app(settings=settings, client=sip, brain=brain, http_client=graph)
    return TestClient(app), app


def dm_event(
    sender_id: str = SENDER,
    text: str | None = "hello jarvis",
    *,
    mid: str = "mid.1",
    is_echo: bool = False,
    attachments: list | None = None,
) -> dict:
    message: dict = {"mid": mid, "is_echo": is_echo}
    if text is not None:
        message["text"] = text
    if attachments is not None:
        message["attachments"] = attachments
    return {
        "sender": {"id": sender_id},
        "recipient": {"id": ACCOUNT_ID},
        "timestamp": 1798600000000,
        "message": message,
    }


def dm_payload(*events: dict, entry_extra: dict | None = None) -> dict:
    entry = {"id": ACCOUNT_ID, "time": 1798600000000, "messaging": list(events)}
    if entry_extra:
        entry.update(entry_extra)
    return {"object": "instagram", "entry": [entry]}


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def post_dm(client: TestClient, payload, *, headers: dict | None = None):
    return client.post(VERIFY_URL, json=payload, headers=headers or {})


# --------------------------------------------------------------------------- configuration
def test_instagram_settings_defaults_derived_flag_and_secret_safety():
    default = make_settings()
    assert default.ig_access_token == "" and default.ig_verify_token == ""
    assert default.ig_app_secret == "" and default.ig_allowed_sender_id == ""
    assert default.ig_enabled is False
    assert "instagram=not configured" in default.describe()

    configured = make_settings(
        IG_ACCESS_TOKEN=IG_TOKEN, IG_VERIFY_TOKEN=VERIFY_TOKEN, IG_APP_SECRET=APP_SECRET,
        IG_ALLOWED_SENDER_ID=SENDER,
    )
    assert configured.ig_enabled is True
    described = configured.describe()
    assert "instagram=configured" in described
    for secret in (IG_TOKEN, VERIFY_TOKEN, APP_SECRET):
        assert secret not in described
        assert secret not in repr(configured)
    # The optional sender ID is not a credential, but it is also kept out of the log summary.
    assert SENDER not in described

    # Only one of the two required tokens is not enough: Instagram stays cleanly disabled.
    for options in (
        {"IG_ACCESS_TOKEN": "", "IG_VERIFY_TOKEN": VERIFY_TOKEN},
        {"IG_ACCESS_TOKEN": IG_TOKEN, "IG_VERIFY_TOKEN": ""},
        {"IG_ACCESS_TOKEN": "   ", "IG_VERIFY_TOKEN": "   "},
    ):
        partial = make_settings(**options)
        assert partial.ig_enabled is False
        assert "instagram=not configured" in partial.describe()

    # Blank optional values are fine.
    blank = make_settings(
        IG_ACCESS_TOKEN=IG_TOKEN, IG_VERIFY_TOKEN=VERIFY_TOKEN, IG_APP_SECRET="  ", IG_ALLOWED_SENDER_ID="  "
    )
    assert blank.ig_enabled is True and blank.ig_app_secret == "" and blank.ig_allowed_sender_id == ""


def test_webhook_service_enabled_flag_requires_both_tokens():
    assert InstagramWebhook(settings=make_settings(IG_ACCESS_TOKEN=IG_TOKEN)).enabled is False
    assert InstagramWebhook(settings=make_settings(IG_VERIFY_TOKEN=VERIFY_TOKEN)).enabled is False
    both = InstagramWebhook(settings=make_settings(IG_ACCESS_TOKEN=IG_TOKEN, IG_VERIFY_TOKEN=VERIFY_TOKEN))
    assert both.enabled is True


# --------------------------------------------------------------------------- signature + parsing
def test_verify_signature_checks_the_hmac_of_the_raw_body():
    body = b'{"object":"instagram"}'
    good = sign(body)
    assert good.startswith("sha256=")
    assert verify_signature(APP_SECRET, body, good) is True
    assert verify_signature(APP_SECRET, body, good.upper().replace("SHA256=", "sha256=")) is True
    # Wrong body, wrong secret, malformed or missing header, prefix-only header.
    assert verify_signature(APP_SECRET, body + b" ", good) is False
    assert verify_signature(APP_SECRET, body, sign(body, "other-secret")) is False
    assert verify_signature(APP_SECRET, body, good[len("sha256="):]) is False
    assert verify_signature(APP_SECRET, body, "sha1=abcdef") is False
    assert verify_signature(APP_SECRET, body, "") is False
    assert verify_signature(APP_SECRET, body, None) is False
    assert verify_signature(APP_SECRET, body, "sha256=") is False
    # No app secret configured means signature checking is off.
    assert verify_signature("", body, "") is True
    assert verify_signature("  ", body, None) is True


def test_parse_direct_messages_extracts_only_answerable_text_dms():
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": ACCOUNT_ID,
                "messaging": [
                    dm_event(SENDER, "  first   message ", mid="mid.1"),
                    dm_event(SENDER, "echo from the bot itself", mid="mid.echo", is_echo=True),
                    dm_event(SENDER, "", mid="mid.empty"),
                    dm_event(SENDER, "   ", mid="mid.blank"),
                    dm_event(SENDER, None, mid="mid.attach", attachments=[{"type": "image", "payload": {"url": "x"}}]),
                    {"sender": {"id": SENDER}, "recipient": {"id": ACCOUNT_ID}, "read": {"mid": "mid.1"}},
                    {"sender": {"id": SENDER}, "recipient": {"id": ACCOUNT_ID}, "reaction": {"mid": "mid.1", "emoji": "love"}},
                    {"recipient": {"id": ACCOUNT_ID}, "message": {"mid": "mid.nosender", "text": "who"}},
                    {"sender": {"id": SENDER}, "recipient": {"id": ACCOUNT_ID}, "message": {"mid": "mid.nontext", "text": 42}},
                    "not-an-event",
                    None,
                    dm_event(SENDER, "first message", mid="mid.1"),  # duplicate delivery of mid.1
                ],
            },
            "not-an-entry",
            {"id": ACCOUNT_ID, "messaging": "not-a-list"},
            {"id": ACCOUNT_ID},
        ],
    }
    messages = parse_direct_messages(payload)
    assert len(messages) == 1
    only = messages[0]
    assert only.sender_id == SENDER
    assert only.text == "first message"
    assert only.recipient_id == ACCOUNT_ID
    assert only.message_id == "mid.1"


def test_parse_direct_messages_without_mid_are_not_deduplicated():
    payload = dm_payload(
        {"sender": {"id": SENDER}, "recipient": {"id": ACCOUNT_ID}, "message": {"text": "one"}},
        {"sender": {"id": SENDER}, "recipient": {"id": ACCOUNT_ID}, "message": {"text": "two"}},
    )
    assert [message.text for message in parse_direct_messages(payload)] == ["one", "two"]


def test_parse_direct_messages_enforces_allowed_sender_id():
    payload = dm_payload(
        dm_event(SENDER, "from me", mid="mid.a"),
        dm_event(OTHER_SENDER, "from a stranger", mid="mid.b"),
        dm_event("  " + SENDER + "  ", "padded id", mid="mid.c"),
    )
    allowed = parse_direct_messages(payload, allowed_sender_id=SENDER)
    assert [(message.sender_id, message.text) for message in allowed] == [
        (SENDER, "from me"), (SENDER, "padded id"),
    ]
    # No restriction when the allowlist is unset or blank.
    assert len(parse_direct_messages(payload)) == 3
    assert len(parse_direct_messages(payload, allowed_sender_id="   ")) == 3
    assert len(parse_direct_messages(payload, allowed_sender_id=OTHER_SENDER)) == 1


@pytest.mark.parametrize(
    "payload",
    [None, [], "text", 5, {}, {"entry": None}, {"entry": {}}, {"entry": [None, 3, {"messaging": "x"}]},
     {"entry": [{"messaging": [None, "x", {"sender": "not-a-dict", "message": {"text": "hi"}}]}]},
     {"entry": [{"messaging": [{"sender": {"id": None}, "message": {"text": "hi"}}]}]}],
)
def test_parse_direct_messages_tolerates_malformed_payloads(payload):
    assert parse_direct_messages(payload) == []


def test_outgoing_text_normalizes_whitespace_and_truncates_to_instagram_limit():
    assert outgoing_text(None) == ""
    assert outgoing_text("  Good   evening,\n sir.  ") == "Good evening, sir."
    short = "a" * MAX_TEXT_CHARS
    assert outgoing_text(short) == short
    long = outgoing_text("word " * 400)
    assert len(long) == MAX_TEXT_CHARS
    assert long.endswith("...") and "   " not in long


# --------------------------------------------------------------------------- GET verification
def test_get_verification_returns_the_challenge_for_the_right_token():
    client, _ = make_client()
    response = client.get(
        VERIFY_URL,
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "challenge-12345"},
    )
    assert response.status_code == 200
    assert response.text == "challenge-12345"


@pytest.mark.parametrize(
    "params",
    [
        {"hub.mode": "subscribe", "hub.verify_token": "wrong-token", "hub.challenge": "c"},
        {"hub.mode": "unsubscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "c"},
        {"hub.mode": "SUBSCRIBE", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "c"},
        {"hub.mode": "subscribe", "hub.challenge": "c"},
        {"hub.verify_token": VERIFY_TOKEN, "hub.challenge": "c"},
        {"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN + "x", "hub.challenge": "c"},
        {"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "c"},
        {},
    ],
)
def test_get_verification_rejects_wrong_mode_token_or_missing_params(params):
    client, _ = make_client()
    response = client.get(VERIFY_URL, params=params)
    assert response.status_code == 403
    assert response.json()["ok"] is False
    assert "challenge" not in response.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"IG_ACCESS_TOKEN": None},
        {"IG_VERIFY_TOKEN": None},
        {"IG_ACCESS_TOKEN": None, "IG_VERIFY_TOKEN": None},
        {"IG_ACCESS_TOKEN": "", "IG_VERIFY_TOKEN": ""},
        {"IG_ACCESS_TOKEN": "   ", "IG_VERIFY_TOKEN": "   "},
    ],
)
def test_instagram_routes_are_disabled_cleanly_without_both_tokens(overrides):
    brain, graph, sip = FakeBrain(), FakeGraph(), FakeSip()
    client, _ = make_client(brain=brain, graph=graph, sip=sip, **overrides)

    verified = client.get(
        VERIFY_URL,
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "c"},
    )
    assert verified.status_code == 403
    assert verified.json()["error"] == "instagram_disabled"

    posted = post_dm(client, dm_payload(dm_event()))
    assert posted.status_code == 403
    assert posted.json()["error"] == "instagram_disabled"
    assert brain.calls == [] and graph.calls == []

    # SIP and the existing HTTP API are completely unaffected.
    health = client.get("/health")
    assert health.status_code == 200 and health.json()["ok"] is True
    call = client.post("/call", json={"message": "Hello sir"}, headers={"X-Trigger-Secret": SECRET})
    assert call.status_code == 200
    assert sip.placed == [("sip:owner@sip.linphone.org", "Hello sir")]


# --------------------------------------------------------------------------- POST: ignored events
def test_post_ignores_echo_messages_from_the_bot():
    brain, graph = FakeBrain(), FakeGraph()
    client, app = make_client(brain=brain, graph=graph)
    payload = dm_payload(dm_event(SENDER, "Echo of the bot's own reply", mid="mid.echo", is_echo=True))
    response = post_dm(client, payload)
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    assert brain.calls == [] and graph.calls == []
    assert app.state.instagram.history_for(SENDER) == []


def test_post_ignores_empty_non_text_events_and_mixed_payloads_answer_only_real_dms():
    brain, graph = FakeBrain(["Only the real DM is answered, sir."]), FakeGraph()
    client, _ = make_client(brain=brain, graph=graph)
    events = [
        dm_event(SENDER, "", mid="mid.empty"),
        dm_event(SENDER, "   ", mid="mid.blank"),
        dm_event(SENDER, None, mid="mid.attachment", attachments=[{"type": "share", "payload": {"url": "x"}}]),
        {"sender": {"id": SENDER}, "recipient": {"id": ACCOUNT_ID}, "read": {"mid": "mid.x"}},
        {"sender": {"id": SENDER}, "recipient": {"id": ACCOUNT_ID}, "message": {"mid": "mid.echo", "is_echo": True, "text": "echo"}},
        dm_event(SENDER, "real question", mid="mid.real"),
    ]
    response = post_dm(client, dm_payload(*events))
    assert response.status_code == 200
    assert response.json() == {"ok": True, "status": "accepted", "messages": 1}
    assert [call[1] for call in brain.calls] == ["real question"]
    assert len(graph.calls) == 1 and graph.calls[0]["json"]["message"]["text"] == "Only the real DM is answered, sir."

    # A payload with nothing answerable is acknowledged with 200 so Meta does not retry it.
    ignored = post_dm(client, dm_payload(dm_event(SENDER, "echo", mid="mid.e2", is_echo=True)))
    assert ignored.status_code == 200 and ignored.json()["status"] == "ignored"
    assert len(brain.calls) == 1 and len(graph.calls) == 1


# --------------------------------------------------------------------------- POST: the happy path
def test_post_dm_replies_through_the_brain_and_the_graph_api():
    brain = FakeBrain(["Good evening, sir. How may I help?"])
    graph = FakeGraph()
    client, _ = make_client(brain=brain, graph=graph)

    response = post_dm(client, dm_payload(dm_event(SENDER, "  hello   JARVIS ", mid="mid.1")))

    assert response.status_code == 200
    assert response.json() == {"ok": True, "status": "accepted", "messages": 1}
    # Brain receives the normalized text and an empty history on the first message.
    assert brain.calls == [([], "hello JARVIS")]
    assert len(graph.calls) == 1
    sent = graph.calls[0]
    assert sent["url"] == "https://graph.facebook.com/v27.0/me/messages" == SEND_MESSAGES_URL
    assert sent["headers"]["Authorization"] == f"Bearer {IG_TOKEN}"
    assert sent["headers"]["Content-Type"] == "application/json"
    assert sent["json"] == {"recipient": {"id": SENDER}, "message": {"text": "Good evening, sir. How may I help?"}}


def test_send_url_uses_ig_account_id_env_and_falls_back_to_me(monkeypatch):
    monkeypatch.delenv("IG_ACCOUNT_ID", raising=False)
    base = "https://graph.facebook.com/v27.0"
    assert SEND_MESSAGES_URL == f"{base}/me/messages"
    assert send_messages_url() == f"{base}/me/messages"
    assert send_messages_url("") == f"{base}/me/messages"
    assert send_messages_url("   ") == f"{base}/me/messages"

    # IG_ACCOUNT_ID is read at send time and whitespace around it is ignored.
    monkeypatch.setenv("IG_ACCOUNT_ID", f"  {ACCOUNT_ID}  ")
    assert send_messages_url() == f"{base}/{ACCOUNT_ID}/messages"
    assert send_messages_url("") == f"{base}/me/messages"

    # Blank values fall back to /me/messages.
    for blank in ("", "   "):
        monkeypatch.setenv("IG_ACCOUNT_ID", blank)
        assert send_messages_url() == f"{base}/me/messages"


def test_ig_account_id_targets_both_dm_replies_and_sender_actions(monkeypatch):
    monkeypatch.setenv("IG_ACCOUNT_ID", ACCOUNT_ID)
    expected = f"https://graph.facebook.com/v27.0/{ACCOUNT_ID}/messages"
    graph = FakeGraph()
    client, _ = make_client(brain=FakeBrain(["At your service, sir."]), graph=graph)

    post_dm(client, dm_payload(dm_event(SENDER, "hello", mid="mid.account")))
    assert graph.calls[-1]["url"] == expected

    webhook = InstagramWebhook(
        settings=make_settings(IG_ACCESS_TOKEN=IG_TOKEN, IG_VERIFY_TOKEN=VERIFY_TOKEN), http_client=graph
    )
    assert asyncio.run(webhook._send_sender_action(OTHER_SENDER, "mark_seen")) is True
    assert graph.calls[-1]["url"] == expected


def test_post_enforces_ig_allowed_sender_id():
    brain, graph = FakeBrain(["At your service, sir."]), FakeGraph()
    client, _ = make_client(brain=brain, graph=graph, IG_ALLOWED_SENDER_ID=SENDER)

    stranger = post_dm(client, dm_payload(dm_event(OTHER_SENDER, "open chrome on the laptop", mid="mid.stranger")))
    assert stranger.status_code == 200
    # The webhook accepts every sender so guest mode can be offered; with no IG_GUEST_API_KEY the
    # background task quietly ignores the non-owner DM without touching the brain or Graph API.
    assert stranger.json()["status"] == "accepted" and stranger.json()["messages"] == 1
    assert brain.calls == [] and graph.calls == []

    owner = post_dm(client, dm_payload(dm_event(SENDER, "open chrome on the laptop", mid="mid.owner")))
    assert owner.status_code == 200 and owner.json()["status"] == "accepted"
    assert [call[1] for call in brain.calls] == ["open chrome on the laptop"]
    assert graph.calls[0]["json"]["recipient"] == {"id": SENDER}
    assert graph.calls[0]["json"]["message"] == {"text": "At your service, sir."}


def test_post_keeps_a_short_per_sender_history_of_the_last_six_messages():
    brain, graph = FakeBrain(), FakeGraph()
    # Both senders are owners so the second sender exercises per-sender history isolation.
    client, app = make_client(
        brain=brain, graph=graph, IG_ALLOWED_SENDER_ID=f"{SENDER},{OTHER_SENDER}"
    )

    total = MAX_HISTORY_TURNS + 3  # the oldest 3 turns must be dropped by the end
    for index in range(total):
        response = post_dm(client, dm_payload(dm_event(SENDER, f"message {index}", mid=f"mid.{index}")))
        assert response.status_code == 200 and response.json()["status"] == "accepted"

    assert [call[1] for call in brain.calls] == [f"message {index}" for index in range(total)]
    for index, (history, _text) in enumerate(brain.calls):
        first_kept = max(0, index - MAX_HISTORY_TURNS)
        expected = [
            item
            for turn in range(first_kept, index)
            for item in (
                {"role": "user", "content": f"message {turn}"},
                {"role": "assistant", "content": f"Reply to message {turn}, sir."},
            )
        ]
        assert history == expected
        assert all(item["role"] in ("user", "assistant") for item in history)
    # DMs keep only the last 6 messages (MAX_HISTORY_TURNS exchanges of user + assistant).
    assert MAX_HISTORY_TURNS == 3
    last_history = brain.calls[-1][0]
    assert len(last_history) == 6 == 2 * MAX_HISTORY_TURNS
    assert last_history[0] == {"role": "user", "content": f"message {total - 1 - MAX_HISTORY_TURNS}"}
    assert last_history[-1] == {"role": "assistant", "content": f"Reply to message {total - 2}, sir."}
    assert len(graph.calls) == total

    # A different sender starts with a clean history and does not disturb the first sender's.
    post_dm(client, dm_payload(dm_event(OTHER_SENDER, "who are you?", mid="mid.other")))
    assert brain.calls[-1] == ([], "who are you?")
    post_dm(client, dm_payload(dm_event(SENDER, "message 9", mid="mid.9")))
    final_history = brain.calls[-1][0]
    assert [item["content"] for item in final_history if item["role"] == "user"] == [
        f"message {index}" for index in range(total - MAX_HISTORY_TURNS, total)
    ]
    assert final_history[-1] == {"role": "assistant", "content": f"Reply to message {total - 1}, sir."}
    assert len(final_history) == 2 * MAX_HISTORY_TURNS


def test_post_trims_replies_to_the_instagram_text_limit():
    long_reply = "This is a long reply. " * 80  # well over 1000 characters
    brain = FakeBrain([long_reply])
    graph = FakeGraph()
    client, _ = make_client(brain=brain, graph=graph)
    response = post_dm(client, dm_payload(dm_event(SENDER, "tell me everything", mid="mid.1")))
    assert response.status_code == 200
    sent_text = graph.calls[0]["json"]["message"]["text"]
    assert len(sent_text) == MAX_TEXT_CHARS
    assert sent_text.endswith("...")
    # The stored history matches what was actually sent, so the model sees its real message.
    assert brain.calls[0][0] == []
    assert client.app.state.instagram.history_for(SENDER)[-1] == {"role": "assistant", "content": sent_text}


# --------------------------------------------------------------------------- POST: signature and payload errors
def test_post_verifies_x_hub_signature_when_ig_app_secret_is_set():
    brain, graph = FakeBrain(["Verified reply, sir."]), FakeGraph()
    client, _ = make_client(brain=brain, graph=graph, IG_APP_SECRET=APP_SECRET)
    payload = dm_payload(dm_event(SENDER, "hello", mid="mid.1"))
    body = json.dumps(payload).encode("utf-8")

    # Missing, wrong-secret and wrong-body signatures are all rejected before any work is done.
    for headers in (
        {"Content-Type": "application/json"},
        {"Content-Type": "application/json", "X-Hub-Signature-256": ""},
        {"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=" + "0" * 64},
        {"Content-Type": "application/json", "X-Hub-Signature-256": sign(body, "other-secret")},
        {"Content-Type": "application/json", "X-Hub-Signature-256": sign(body + b"x")},
    ):
        rejected = client.post(VERIFY_URL, content=body, headers=headers)
        assert rejected.status_code == 403
        assert rejected.json()["error"] == "invalid_signature"
    assert brain.calls == [] and graph.calls == []

    accepted = client.post(
        VERIFY_URL, content=body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": sign(body)},
    )
    assert accepted.status_code == 200 and accepted.json()["status"] == "accepted"
    assert [call[1] for call in brain.calls] == ["hello"]
    assert graph.calls[0]["json"]["message"]["text"] == "Verified reply, sir."


def test_post_without_app_secret_does_not_require_a_signature():
    brain, graph = FakeBrain(["No signature needed, sir."]), FakeGraph()
    client, _ = make_client(brain=brain, graph=graph, IG_APP_SECRET=None)
    response = client.post(VERIFY_URL, json=dm_payload(dm_event(SENDER, "hello", mid="mid.1")))
    assert response.status_code == 200 and response.json()["status"] == "accepted"
    assert graph.calls[0]["json"]["message"]["text"] == "No signature needed, sir."


@pytest.mark.parametrize("body", [b"not json at all", b"{", b"\xff\xfe", b""])
def test_post_rejects_an_invalid_or_empty_json_body(body):
    brain, graph = FakeBrain(), FakeGraph()
    client, _ = make_client(brain=brain, graph=graph)
    response = client.post(VERIFY_URL, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_payload"
    assert brain.calls == [] and graph.calls == []


# --------------------------------------------------------------------------- POST: failures
def test_brain_failure_is_acknowledged_without_sending_or_remembering():
    brain = FakeBrain(error=BrainError("Groq is rate limited right now, sir."))
    graph = FakeGraph()
    client, app = make_client(brain=brain, graph=graph)

    response = post_dm(client, dm_payload(dm_event(SENDER, "hello", mid="mid.1")))
    assert response.status_code == 200 and response.json()["status"] == "accepted"
    assert len(brain.calls) == 1
    assert graph.calls == []
    assert app.state.instagram.history_for(SENDER) == []

    # A later successful exchange starts from a clean history again.
    brain.error = None
    brain.replies = ["Back online, sir."]
    post_dm(client, dm_payload(dm_event(SENDER, "are you there?", mid="mid.2")))
    assert brain.calls[-1] == ([], "are you there?")
    assert graph.calls[0]["json"]["message"]["text"] == "Back online, sir."


def test_blank_brain_reply_is_not_sent_or_remembered():
    brain, graph = FakeBrain(["   "]), FakeGraph()
    client, app = make_client(brain=brain, graph=graph)
    response = post_dm(client, dm_payload(dm_event(SENDER, "hello", mid="mid.1")))
    assert response.status_code == 200
    assert graph.calls == []
    assert app.state.instagram.history_for(SENDER) == []


def test_graph_api_rejection_or_network_error_is_handled_and_the_turn_is_not_remembered():
    brain, graph = FakeBrain(["First try, sir.", "Second try, sir."]), FakeGraph(status_code=500)
    client, app = make_client(brain=brain, graph=graph)

    rejected = post_dm(client, dm_payload(dm_event(SENDER, "hello", mid="mid.1")))
    assert rejected.status_code == 200 and rejected.json()["status"] == "accepted"
    assert len(graph.calls) == 1
    # The reply never reached the user, so it is not fed back to the model as conversation history.
    assert app.state.instagram.history_for(SENDER) == []

    # A network error is also swallowed: the webhook still answers 200 and nothing crashes.
    graph.error = httpx.ConnectError("graph unreachable")
    graph.status_code = 200
    errored = post_dm(client, dm_payload(dm_event(SENDER, "hello again", mid="mid.2")))
    assert errored.status_code == 200 and errored.json()["status"] == "accepted"
    assert brain.calls[-1] == ([], "hello again")
    assert app.state.instagram.history_for(SENDER) == []

    # Once the Graph API recovers the next exchange is remembered normally.
    graph.error = None
    brain.replies = ["Third time lucky, sir."]
    ok = post_dm(client, dm_payload(dm_event(SENDER, "third time", mid="mid.3")))
    assert ok.status_code == 200
    assert graph.calls[-1]["json"]["message"]["text"] == "Third time lucky, sir."
    assert app.state.instagram.history_for(SENDER) == [
        {"role": "user", "content": "third time"},
        {"role": "assistant", "content": "Third time lucky, sir."},
    ]


def test_send_message_returns_false_when_unconfigured_or_without_token():
    webhook = InstagramWebhook(settings=make_settings(), brain=FakeBrain(), http_client=FakeGraph())

    assert asyncio.run(webhook.send_message(SENDER, "hello")) is False
    assert asyncio.run(webhook.process(dm_payload(dm_event()))) == 0  # disabled service does not think either


# --------------------------------------------------------------------------- shared brain end-to-end
def _chat_response(content=None, tool_calls=None) -> httpx.Response:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})


def _pc_call(arguments: dict) -> dict:
    return {"id": "call_pc_1", "type": "function", "function": {"name": "pc_command", "arguments": json.dumps(arguments)}}


async def test_webhook_shares_the_real_brain_with_pc_bridge_and_groq_fallback():
    """End to end: DM -> webhook -> JarvisBrain -> pc_command -> pc_bridge -> Graph API reply.

    The primary Groq model is rate-limited (429), so the brain's fallback model answers and asks
    for the pc_bridge tool, exactly as it would during a SIP call.
    """
    seen: dict = {"groq_models": [], "bridge": [], "graph": [], "tool_results": []}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "graph.facebook.com":
            seen["graph"].append({
                "path": request.url.path,
                "authorization": request.headers.get("authorization"),
                "body": json.loads(request.content),
            })
            return httpx.Response(200, json={"recipient_id": SENDER, "message_id": "mid.sent"})
        if url.startswith(BRIDGE_URL):
            seen["bridge"].append({
                "authorization": request.headers.get("authorization"),
                "body": json.loads(request.content),
            })
            return httpx.Response(200, json={"message": "Opened chrome."})
        if request.url.path.endswith("/chat/completions"):
            payload = json.loads(request.content)
            seen["groq_models"].append(payload["model"])
            if payload["model"] == "openai/gpt-oss-20b":
                return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
            last = payload["messages"][-1]
            if last["role"] == "user":
                return _chat_response(None, [_pc_call({"action": "open_app", "target": "Google Chrome", "text": ""})])
            seen["tool_results"].append(json.loads(last["content"]))
            return _chat_response("Opening Chrome on your laptop now, sir.")
        raise AssertionError(f"unexpected request {url}")

    settings = make_settings(
        TRIGGER_SECRET=SECRET, IG_ACCESS_TOKEN=IG_TOKEN, IG_VERIFY_TOKEN=VERIFY_TOKEN,
        IG_ALLOWED_SENDER_ID=SENDER, PC_BRIDGE_URL=BRIDGE_URL, PC_BRIDGE_TOKEN="bridge-secret",
    )
    shared_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    brain = JarvisBrain(
        groq_api_key="gsk-test",
        chat_model=settings.groq_chat_model,
        fallback_models=settings.groq_fallback_models,
        stt_model=settings.groq_stt_model,
        pc_bridge_url=settings.pc_bridge_url,
        pc_bridge_token=settings.pc_bridge_token,
        client=shared_http,
        clock=lambda: datetime(2026, 12, 30, 9, 30),
    )
    assert brain.model_chain == ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    app = create_app(settings=settings, client=None, brain=brain, http_client=shared_http)
    client = TestClient(app)

    accepted = post_dm(client, dm_payload(dm_event(SENDER, "open chrome on my laptop", mid="mid.1")))
    assert accepted.status_code == 200 and accepted.json()["status"] == "accepted"

    # The 429 on the primary model switched straight to the fallback model, which called pc_command.
    assert seen["groq_models"] == [
        "openai/gpt-oss-20b", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "openai/gpt-oss-120b",
    ]
    assert seen["bridge"] == [
        {"authorization": "Bearer bridge-secret", "body": {"action": "open_app", "target": "chrome", "text": ""}}
    ]
    assert len(seen["tool_results"]) == 1 and seen["tool_results"][0]["ok"] is True
    # The reply went back to Instagram with the system-user token.
    assert len(seen["graph"]) == 1
    assert seen["graph"][0]["path"] == "/v27.0/me/messages"
    assert seen["graph"][0]["authorization"] == f"Bearer {IG_TOKEN}"
    assert seen["graph"][0]["body"] == {
        "recipient": {"id": SENDER},
        "message": {"text": "Opening Chrome on your laptop now, sir."},
    }
    # And the exchange is kept in the per-sender history for the next DM.
    assert app.state.instagram.history_for(SENDER) == [
        {"role": "user", "content": "open chrome on my laptop"},
        {"role": "assistant", "content": "Opening Chrome on your laptop now, sir."},
    ]
    await shared_http.aclose()


# --------------------------------------------------------------------------- guest mode: live browser search
class RecordingHTTP:
    """Fake async HTTP client that records every POST and returns canned responses in order."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": dict(headers or {}), "json": json})
        item = self.responses.pop(0) if self.responses else httpx.Response(200, json={})
        if isinstance(item, Exception):
            raise item
        return item


def groq_reply(content: str, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        json={"choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]},
    )


def guest_webhook(
    http, *, models: str = "", api_key: str = "gsk-guest-test", allowed: str = "", company: str = ""
) -> InstagramWebhook:
    settings = SimpleNamespace(
        ig_access_token=IG_TOKEN,
        ig_guest_api_key=api_key,
        ig_guest_models=models,
        ig_allowed_sender_id=allowed,
        company_name=company,
    )
    return InstagramWebhook(settings=settings, brain=None, http_client=http)


def graph_ok(recipient: str = OTHER_SENDER) -> httpx.Response:
    return httpx.Response(200, json={"recipient_id": recipient, "message_id": "mid.sent"})


class SlowGroqHTTP(RecordingHTTP):
    """RecordingHTTP whose Groq call takes `delay` seconds, to exercise the slow-reply watcher.

    The canned response is popped when the call starts so concurrent placeholder DMs take the
    next response in order while the Groq call is still sleeping.
    """

    def __init__(self, delay: float, *responses) -> None:
        super().__init__(*responses)
        self.delay = delay

    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": dict(headers or {}), "json": json})
        item = self.responses.pop(0) if self.responses else httpx.Response(200, json={})
        if url == GROQ_CHAT_COMPLETIONS_URL:
            await asyncio.sleep(self.delay)
        if isinstance(item, Exception):
            raise item
        return item


def post_kind(call: dict) -> tuple:
    """Classify a recorded POST as a sender action, a DM, or a Groq chat call."""
    if call["url"] == GROQ_CHAT_COMPLETIONS_URL:
        return ("groq", call["json"]["model"])
    body = call["json"]
    if "sender_action" in body:
        return ("action", body["sender_action"])
    return ("dm", body["message"]["text"])


def test_guest_llm_enables_browser_search_with_citations_disabled_for_both_gpt_oss_models(monkeypatch):
    monkeypatch.delenv("IG_GUEST_MODELS", raising=False)
    # The first model is rate-limited so the same call also walks the second guest model.
    http = RecordingHTTP(
        httpx.Response(429, json={"error": {"message": "Rate limit reached for model openai/gpt-oss-120b"}}),
        groq_reply("It is sunny in Lahore right now, sir."),
    )
    webhook = guest_webhook(http)
    assert webhook.guest_models == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]

    reply = asyncio.run(webhook._call_guest_llm([], "what is the weather in Lahore?"))
    assert reply == "It is sunny in Lahore right now, sir."

    payloads = [call["json"] for call in http.calls]
    assert [payload["model"] for payload in payloads] == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    for payload in payloads:
        assert payload["tools"] == [{"type": "browser_search"}]
        assert payload["citation_options"] == "disabled"
        assert "tool_choice" not in payload
        assert payload["max_tokens"] == 350
        assert payload["messages"][0]["role"] == "system"
        assert payload["messages"][-1] == {"role": "user", "content": "what is the weather in Lahore?"}
    # Guest mode still uses its own key and the Groq chat completions endpoint, with no extra keys.
    assert all(call["url"] == GROQ_CHAT_COMPLETIONS_URL for call in http.calls)
    assert all(call["headers"]["Authorization"] == "Bearer gsk-guest-test" for call in http.calls)


def test_guest_llm_does_not_send_browser_search_to_non_gpt_oss_models():
    http = RecordingHTTP(
        httpx.Response(400, json={"error": {"message": "tool browser_search is not supported by this model"}}),
        groq_reply("Back on a gpt-oss model, sir."),
    )
    webhook = guest_webhook(http, models="qwen/qwen3.8-27b, openai/gpt-oss-20b")
    reply = asyncio.run(webhook._call_guest_llm([], "what is the latest news?"))
    assert reply == "Back on a gpt-oss model, sir."

    qwen_payload, gpt_payload = [call["json"] for call in http.calls]
    assert qwen_payload["model"] == "qwen/qwen3.8-27b"
    assert "tools" not in qwen_payload and "citation_options" not in qwen_payload
    assert gpt_payload["model"] == "openai/gpt-oss-20b"
    assert gpt_payload["tools"] == [{"type": "browser_search"}]
    assert gpt_payload["citation_options"] == "disabled"


def test_guest_reply_text_strips_link_clutter_and_stays_under_800_characters():
    raw = (
        "Here is the gist, sir: the launch is confirmed for Friday. "
        "Read more at https://example.com/very/long/path?utm_source=x and "
        "[the full report](https://example.com/report)."
    )
    cleaned = guest_reply_text(raw)
    assert "http" not in cleaned and "example.com" not in cleaned and "](" not in cleaned
    assert "the launch is confirmed for Friday" in cleaned
    assert "the full report" in cleaned
    assert len(cleaned) < MAX_GUEST_REPLY_CHARS

    long_reply = " ".join(["Live updates are coming in from the city, sir."] * 40)
    capped = guest_reply_text(long_reply)
    assert len(capped) < MAX_GUEST_REPLY_CHARS
    assert capped.endswith("...")
    assert "  " not in capped
    # Raw JSON is never sent to a guest as if it were a sentence.
    assert guest_reply_text('{"answer": "json is not a DM"}') == ""
    assert guest_reply_text("   ") == ""


def test_guest_dm_with_live_search_reply_is_cleaned_and_capped_before_sending():
    long_raw = (
        "Here is what I found, sir: [the launch](https://example.com/launch) is confirmed for Friday, "
        "and https://example.com/live has the running updates. "
        + " ".join(["Traffic is heavy on the main road, sir."] * 30)
    )
    http = RecordingHTTP(
        groq_reply(long_raw),
        httpx.Response(200, json={"recipient_id": OTHER_SENDER, "message_id": "mid.sent"}),
    )
    webhook = guest_webhook(http, models="openai/gpt-oss-120b")

    sent = asyncio.run(webhook._answer_guest(DirectMessage(sender_id=OTHER_SENDER, text="latest news?")))
    assert sent is True

    groq_call, graph_call = http.calls
    assert groq_call["json"]["tools"] == [{"type": "browser_search"}]
    assert groq_call["json"]["citation_options"] == "disabled"
    assert graph_call["url"] == SEND_MESSAGES_URL
    sent_text = graph_call["json"]["message"]["text"]
    assert len(sent_text) < MAX_GUEST_REPLY_CHARS
    assert "http" not in sent_text and "example.com" not in sent_text and "](" not in sent_text
    assert sent_text.endswith("...")
    # The next DM in this guest conversation sees the clean, capped reply, not raw link clutter.
    history = webhook._guest_history[OTHER_SENDER]
    assert history[-1] == {"role": "assistant", "content": sent_text}


# --------------------------------------------------------------------------- guest mode: lead capture
def test_guest_prompt_uses_neutral_wording_by_default_and_keeps_attribution():
    prompt = GUEST_SYSTEM_PROMPT.lower()
    # Attribution stays; no company is named unless COMPANY_NAME is configured.
    assert "built by ghilman muhammad" in prompt
    assert "owned by" not in prompt
    assert "team behind jarvis" in prompt and "what the team offers" in prompt
    assert guest_system_prompt("   ") == GUEST_SYSTEM_PROMPT
    for topic in ("customer support", "bpo", "outsourcing", "pricing", "hiring", "agency services"):
        assert topic in prompt
    # Asks naturally for the three follow-up details when a business inquiry comes in.
    assert "name" in prompt and "business or website" in prompt and "email" in prompt
    assert "follow up" in prompt
    # Live browser search guidance and the no-personal-access rule are kept from before.
    assert "live internet search" in prompt and "no access to any private devices" in prompt
    # The [LEAD: ...] tag is internal and the prompt says so; Guest mode still gets no function tools.
    assert "[lead: email=" in prompt and "never mention it to the guest" in prompt


def test_guest_prompt_names_the_configured_company():
    prompt = guest_system_prompt("  Acme   Co ").lower()
    assert "built by ghilman muhammad" in prompt
    assert "owned by acme co" in prompt
    assert "acme co is the company behind jarvis" in prompt
    assert "what acme co does" in prompt
    assert "the team behind jarvis" not in prompt
    # The rest of the guest guidance is unchanged.
    assert "[lead: email=" in prompt and "never mention it to the guest" in prompt


def test_split_lead_tag_strips_internal_tags_from_the_guest_reply():
    text, fields = split_lead_tag(
        "Happy to help, sir. What is your email? [LEAD: email=zara@example.com | summary=Wants support agents]"
    )
    assert "LEAD" not in text.upper()
    assert text.strip() == "Happy to help, sir. What is your email?"
    assert fields == {"email": "zara@example.com", "summary": "Wants support agents"}
    # A bare or malformed tag is removed too and never reaches the guest; no junk fields are kept.
    stripped, junk = split_lead_tag("Hello, sir. [LEAD] [lead: nonsense]")
    assert "LEAD" not in stripped.upper() and junk == {}
    # Replies without a tag are untouched.
    assert split_lead_tag("Just a normal reply, sir.") == ("Just a normal reply, sir.", {})


def test_lead_detection_finds_emails_and_business_inquiries_without_tools():
    # An email shared by the guest, even without any tag.
    assert detect_guest_lead("You can reach me at Ali.Khan@Example.com.", "") == (
        "ali.khan@example.com", "You can reach me at Ali.Khan@Example.com.",
    )
    # A clear business inquiry without an email yet.
    email, summary = detect_guest_lead("Do you do BPO and customer support for startups?", "Acme Co. ...")
    assert email == "" and "BPO" in summary and "customer support" in summary
    for question in ("pricing for my store?", "are you hiring writers?", "I need an agency for my business"):
        assert detect_guest_lead(question, "Sure, sir.")[1] == question
    # Ordinary chat is not a lead.
    for chat in ("what is the weather in Lahore?", "haha nice meme", "latest news?", "who won the match?"):
        assert detect_guest_lead(chat, "Nothing major, sir.") == ("", "")
    # The model's tag wins for email and summary; the email is normalised to lower case.
    fields = {"email": "Lead@Example.com", "summary": "Wants 5 support agents for the online store."}
    assert detect_guest_lead("pricing for my store?", "Sure, sir.", fields=fields) == (
        "lead@example.com", "Wants 5 support agents for the online store.",
    )
    # A tag with only a summary still counts as an inquiry; long summaries become one short line.
    email, summary = detect_guest_lead("hello", "Hi, sir.", fields={"summary": "need help " * 60})
    assert email == "" and len(summary) <= 160 and summary.endswith("...") and "\n" not in summary


def test_guest_lead_alerts_the_first_owner_once_per_sender_and_email(monkeypatch, caplog):
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    monkeypatch.delenv("IG_GUEST_MODELS", raising=False)
    second_owner = "17841400000000002"
    tag_reply = (
        "Acme Co. runs customer support and BPO for growing businesses, sir. "
        "Could I get your name, business and email so the team can follow up? "
        "[LEAD: email=Zara@Example.com | summary=Needs 5 support agents for her online store]"
    )
    http = RecordingHTTP(
        # Turn 1: inquiry + email, tagged by the model -> guest reply, then one alert to the first owner.
        groq_reply(tag_reply), graph_ok(), graph_ok(),
        # Turn 2: the same guest shares the same email again -> guest reply, no second alert.
        groq_reply("Thanks, sir. The team will reach out to zara@example.com shortly."), graph_ok(),
        # Turn 3: a different email -> a new lead and a new alert.
        groq_reply("Noted, sir. The team will follow up at zara.sales@example.com."), graph_ok(), graph_ok(),
    )
    webhook = guest_webhook(http, allowed=f"{SENDER}, {second_owner}", company="Acme")

    with caplog.at_level(logging.INFO, logger="jarvis.instagram"):
        first = asyncio.run(webhook._answer_guest(DirectMessage(
            sender_id=OTHER_SENDER,
            text="Hi, do you offer customer support for my business? I'm Zara, zara@example.com",
        )))
        second = asyncio.run(webhook._answer_guest(DirectMessage(
            sender_id=OTHER_SENDER,
            text="Any update on pricing? My email is zara@example.com again.",
        )))
        third = asyncio.run(webhook._answer_guest(DirectMessage(
            sender_id=OTHER_SENDER,
            text="Actually reach me at zara.sales@example.com about the BPO quote.",
        )))
    assert first is True and second is True and third is True

    kinds = [post_kind(call) for call in http.calls]
    assert [kind for kind, _ in kinds] == ["groq", "dm", "dm", "groq", "dm", "groq", "dm", "dm"]
    # The internal tag never reaches the guest; the DM only contains the clean reply.
    guest_dm = http.calls[1]["json"]
    assert guest_dm["recipient"] == {"id": OTHER_SENDER}
    assert "LEAD" not in guest_dm["message"]["text"].upper()
    assert guest_dm["message"]["text"].startswith("Acme Co. runs customer support and BPO")
    # The system prompt sent to the guest model names the configured company.
    assert "owned by Acme" in http.calls[0]["json"]["messages"][0]["content"]
    assert "zara@example.com" not in json.dumps(guest_dm)
    assert post_kind(http.calls[4]) == ("dm", "Thanks, sir. The team will reach out to zara@example.com shortly.")
    assert post_kind(http.calls[6]) == ("dm", "Noted, sir. The team will follow up at zara.sales@example.com.")

    # Alerts go to the FIRST configured owner ID (never the guest, never the second owner).
    first_alert, second_alert = http.calls[2]["json"], http.calls[7]["json"]
    assert first_alert["recipient"] == {"id": SENDER}
    alert_text = first_alert["message"]["text"]
    assert OTHER_SENDER in alert_text
    assert "Email: zara@example.com" in alert_text
    assert "Summary: Needs 5 support agents for her online store" in alert_text
    assert alert_text.startswith("New Acme guest lead, sir. ")
    assert second_alert["recipient"] == {"id": SENDER}
    assert "Email: zara.sales@example.com" in second_alert["message"]["text"]
    assert OTHER_SENDER in second_alert["message"]["text"]

    lead_logs = [record.getMessage() for record in caplog.records if "Guest lead captured" in record.getMessage()]
    assert lead_logs == [
        f"Guest lead captured from {OTHER_SENDER}",
        f"Guest lead captured from {OTHER_SENDER}",
    ]
    assert sorted(webhook._guest_leads) == [
        (OTHER_SENDER, "zara.sales@example.com"),
        (OTHER_SENDER, "zara@example.com"),
    ]


def test_guest_lead_alert_is_skipped_without_an_owner_but_still_logged(monkeypatch, caplog):
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    http = RecordingHTTP(groq_reply("Sure, sir. What is the best email for the team?", ), graph_ok())
    webhook = guest_webhook(http, models="openai/gpt-oss-20b")
    assert webhook.allowed_sender_ids == ()
    with caplog.at_level(logging.INFO, logger="jarvis.instagram"):
        sent = asyncio.run(webhook._answer_guest(DirectMessage(
            sender_id=OTHER_SENDER, text="I need customer support for my business, here is my email zara@example.com",
        )))
    assert sent is True
    # Only the guest reply was sent; there is no owner to alert, and the lead is still recorded.
    assert [post_kind(call) for call in http.calls] == [
        ("groq", "openai/gpt-oss-20b"), ("dm", "Sure, sir. What is the best email for the team?"),
    ]
    assert (OTHER_SENDER, "zara@example.com") in webhook._guest_leads
    assert any("Guest lead captured from " + OTHER_SENDER in record.getMessage() for record in caplog.records)


def test_guest_business_inquiry_without_email_still_alerts_the_owner(monkeypatch):
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    http = RecordingHTTP(
        groq_reply("Acme Co. handles customer support and outsourcing, sir. What is your name, business and email?"),
        graph_ok(), graph_ok(),
    )
    webhook = guest_webhook(http, models="openai/gpt-oss-20b", allowed=SENDER)
    sent = asyncio.run(webhook._answer_guest(DirectMessage(
        sender_id=OTHER_SENDER, text="Do you outsource customer support for online stores?",
    )))
    assert sent is True
    kinds = [post_kind(call) for call in http.calls]
    assert [kind for kind, _ in kinds] == ["groq", "dm", "dm"]
    alert = http.calls[2]["json"]
    assert alert["recipient"] == {"id": SENDER}
    assert "Email: not shared yet" in alert["message"]["text"]
    assert "Do you outsource customer support for online stores?" in alert["message"]["text"]
    # Without COMPANY_NAME the alert uses neutral wording and the prompt stays neutral too.
    assert alert["message"]["text"].startswith("New guest lead, sir. ")
    assert "the team behind jarvis" in http.calls[0]["json"]["messages"][0]["content"].lower()
    # Dedupe is per (sender_id, email): the same guest asking again without an email does not re-alert.
    http.responses.extend([groq_reply("The team can help, sir. May I have your email?"), graph_ok()])
    asyncio.run(webhook._answer_guest(DirectMessage(sender_id=OTHER_SENDER, text="pricing please?")))
    assert [post_kind(call) for call in http.calls[3:]] == [
        ("groq", "openai/gpt-oss-20b"), ("dm", "The team can help, sir. May I have your email?"),
    ]


# --------------------------------------------------------------------------- guest mode: seen / typing polish
def test_send_sender_action_posts_the_action_and_swallows_errors(monkeypatch, caplog):
    http = RecordingHTTP(graph_ok())
    webhook = guest_webhook(http)
    assert set(SENDER_ACTIONS) == {"mark_seen", "typing_on", "typing_off"}

    assert asyncio.run(webhook._send_sender_action(OTHER_SENDER, "mark_seen")) is True
    call = http.calls[0]
    assert call["url"] == SEND_MESSAGES_URL
    assert call["headers"]["Authorization"] == f"Bearer {IG_TOKEN}"
    assert call["json"] == {"recipient": {"id": OTHER_SENDER}, "sender_action": "mark_seen"}

    # Only the three documented actions are sent; anything else never touches the network.
    assert asyncio.run(webhook._send_sender_action(OTHER_SENDER, "typing_forever")) is False
    assert asyncio.run(webhook._send_sender_action(OTHER_SENDER, "")) is False
    assert len(http.calls) == 1

    # A Graph rejection is swallowed (False, no exception) and only logged at DEBUG.
    with caplog.at_level(logging.DEBUG, logger="jarvis.instagram"):
        rejected = RecordingHTTP(httpx.Response(400, json={"error": {"message": "unsupported"}}))
        assert asyncio.run(guest_webhook(rejected)._send_sender_action(OTHER_SENDER, "typing_on")) is False
        # A network error is swallowed the same way and never crashes the reply.
        broken = RecordingHTTP(httpx.ConnectError("offline"))
        assert asyncio.run(guest_webhook(broken)._send_sender_action(OTHER_SENDER, "typing_off")) is False
    debug_lines = [record for record in caplog.records if record.name == "jarvis.instagram"]
    assert debug_lines and all(record.levelno == logging.DEBUG for record in debug_lines)
    assert any("rejected" in record.getMessage() for record in debug_lines)
    assert any("failed" in record.getMessage() for record in debug_lines)
    # Never a warning or error for an indicator failure, and no token in the log text.
    assert not any(record.levelno >= logging.WARNING for record in debug_lines)
    assert all(IG_TOKEN not in record.getMessage() for record in debug_lines)

    # Without a token or recipient nothing is posted.
    unconfigured = InstagramWebhook(settings=make_settings(), http_client=RecordingHTTP(graph_ok()))
    assert asyncio.run(unconfigured._send_sender_action(OTHER_SENDER, "mark_seen")) is False


def test_guest_answer_sends_seen_then_typing_and_ends_with_typing_off(monkeypatch):
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    http = RecordingHTTP(graph_ok(), graph_ok(), groq_reply("Hello there, sir."), graph_ok(), graph_ok())
    webhook = guest_webhook(http, models="openai/gpt-oss-20b")
    assert asyncio.run(webhook._answer(DirectMessage(sender_id=OTHER_SENDER, text="hello there"))) is True
    assert [post_kind(call) for call in http.calls] == [
        ("action", "mark_seen"),
        ("action", "typing_on"),
        ("groq", "openai/gpt-oss-20b"),
        ("dm", "Hello there, sir."),
        ("action", "typing_off"),
    ]
    # Every sender action goes to the guest, not the owner.
    for call in http.calls:
        if "sender_action" in call["json"]:
            assert call["url"] == SEND_MESSAGES_URL
            assert call["json"]["recipient"] == {"id": OTHER_SENDER}


def test_guest_answer_always_sends_typing_off_even_when_groq_fails(monkeypatch):
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    monkeypatch.delenv("IG_GUEST_MODELS", raising=False)
    boom = httpx.Response(500, json={"error": {"message": "boom"}})
    http = RecordingHTTP(
        httpx.Response(200, json={"success": True}),
        httpx.Response(200, json={"success": True}),
        boom, boom, graph_ok(),
    )
    webhook = guest_webhook(http)
    assert asyncio.run(webhook._answer(DirectMessage(sender_id=OTHER_SENDER, text="hello there"))) is False
    assert [post_kind(call) for call in http.calls] == [
        ("action", "mark_seen"),
        ("action", "typing_on"),
        ("groq", "openai/gpt-oss-120b"),
        ("groq", "openai/gpt-oss-20b"),
        ("action", "typing_off"),
    ]
    assert http.calls[-1]["json"] == {"recipient": {"id": OTHER_SENDER}, "sender_action": "typing_off"}


def test_slow_guest_llm_sends_one_placeholder_dm_and_keeps_typing_on(monkeypatch):
    monkeypatch.setattr(instagram_module, "TYPING_PLACEHOLDER_DELAY_SECONDS", 0.02)
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    http = SlowGroqHTTP(
        0.12,
        graph_ok(), graph_ok(),
        groq_reply("Sorry for the wait, sir: the answer is forty-two."),
        graph_ok(), graph_ok(), graph_ok(), graph_ok(),
    )
    webhook = guest_webhook(http, models="openai/gpt-oss-20b")
    assert asyncio.run(webhook._answer(DirectMessage(sender_id=OTHER_SENDER, text="how many?"))) is True
    assert [post_kind(call) for call in http.calls] == [
        ("action", "mark_seen"),
        ("action", "typing_on"),
        ("groq", "openai/gpt-oss-20b"),
        ("dm", TYPING_PLACEHOLDER_TEXT),
        ("action", "typing_on"),
        ("dm", "Sorry for the wait, sir: the answer is forty-two."),
        ("action", "typing_off"),
    ]
    # Exactly one placeholder, addressed to the guest, and the real reply is still delivered after it.
    placeholders = [call for call in http.calls if call["json"].get("message", {}).get("text") == TYPING_PLACEHOLDER_TEXT]
    assert len(placeholders) == 1 and placeholders[0]["json"]["recipient"] == {"id": OTHER_SENDER}
    assert all(
        call["headers"]["Authorization"] == f"Bearer {IG_TOKEN}"
        for call in http.calls if call["url"] == SEND_MESSAGES_URL
    )
    # The guest's history only records the real exchange, not the placeholder.
    assert webhook._guest_history[OTHER_SENDER] == [
        {"role": "user", "content": "how many?"},
        {"role": "assistant", "content": "Sorry for the wait, sir: the answer is forty-two."},
    ]


def test_fast_guest_llm_sends_no_placeholder(monkeypatch):
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    http = RecordingHTTP(graph_ok(), graph_ok(), groq_reply("Right away, sir."), graph_ok(), graph_ok())
    webhook = guest_webhook(http, models="openai/gpt-oss-20b")
    assert asyncio.run(webhook._answer(DirectMessage(sender_id=OTHER_SENDER, text="ping"))) is True
    assert all(TYPING_PLACEHOLDER_TEXT not in json.dumps(call["json"]) for call in http.calls)
    assert [post_kind(call) for call in http.calls] == [
        ("action", "mark_seen"),
        ("action", "typing_on"),
        ("groq", "openai/gpt-oss-20b"),
        ("dm", "Right away, sir."),
        ("action", "typing_off"),
    ]


def test_owner_answer_is_untouched_by_guest_indicators_and_lead_capture(monkeypatch, caplog):
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    http = RecordingHTTP(graph_ok(SENDER))
    settings = SimpleNamespace(
        ig_access_token=IG_TOKEN,
        ig_guest_api_key="gsk-guest-test",
        ig_guest_models="openai/gpt-oss-20b",
        ig_allowed_sender_id=SENDER,
    )
    brain = FakeBrain(["The team can help, sir. May I take your email?"])
    webhook = InstagramWebhook(settings=settings, brain=brain, http_client=http)
    assert webhook.allowed_sender_ids == (SENDER,)
    with caplog.at_level(logging.INFO, logger="jarvis.instagram"):
        sent = asyncio.run(webhook._answer(DirectMessage(
            sender_id=SENDER, text="I need customer support for my business, my email is lead@example.com",
        )))
    assert sent is True
    # Owner mode: one brain call and one reply DM - no seen/typing actions, no guest LLM, no lead alert.
    assert len(brain.calls) == 1
    assert [post_kind(call) for call in http.calls] == [("dm", "The team can help, sir. May I take your email?")]
    assert http.calls[0]["json"]["recipient"] == {"id": SENDER}
    assert webhook._guest_leads == {}
    assert not any("Guest lead captured" in record.getMessage() for record in caplog.records)


# --------------------------------------------------------------------------- guest mode: rate limit
def test_guest_rate_limit_defaults_to_thirty_per_hour(monkeypatch):
    monkeypatch.delenv("IG_GUEST_RATE_LIMIT", raising=False)
    webhook = guest_webhook(RecordingHTTP())
    assert GUEST_RATE_LIMIT_MAX == 30
    assert webhook.guest_rate_limit == 30
    # 30 messages per sender pass in one hour window; the 31st is rejected for that sender only.
    assert all(webhook._check_guest_rate_limit(OTHER_SENDER) for _ in range(30))
    assert webhook._check_guest_rate_limit(OTHER_SENDER) is False
    assert webhook._check_guest_rate_limit(SENDER) is True


def test_guest_rate_limit_reads_env_and_settings_and_falls_back_to_thirty(monkeypatch):
    # Unset everywhere -> 30.
    monkeypatch.delenv("IG_GUEST_RATE_LIMIT", raising=False)
    assert guest_webhook(RecordingHTTP()).guest_rate_limit == 30
    # Environment variable is read when the settings object has no value.
    monkeypatch.setenv("IG_GUEST_RATE_LIMIT", "7")
    assert guest_webhook(RecordingHTTP()).guest_rate_limit == 7
    # A non-blank settings attribute wins over the environment; surrounding spaces are fine.
    settings = SimpleNamespace(
        ig_access_token=IG_TOKEN, ig_guest_api_key="gsk-guest-test", ig_guest_models="", ig_guest_rate_limit=" 4 ",
    )
    assert InstagramWebhook(settings=settings, brain=None, http_client=RecordingHTTP()).guest_rate_limit == 4
    # An integer attribute works too, and a blank attribute falls back to the env variable.
    settings.ig_guest_rate_limit = 12
    assert InstagramWebhook(settings=settings, brain=None, http_client=RecordingHTTP()).guest_rate_limit == 12
    settings.ig_guest_rate_limit = "   "
    assert InstagramWebhook(settings=settings, brain=None, http_client=RecordingHTTP()).guest_rate_limit == 7
    # Invalid or non-positive values (env or attribute) fall back to 30.
    for bad in ("", "   ", "abc", "0", "-5", "3.5", "thirty"):
        monkeypatch.setenv("IG_GUEST_RATE_LIMIT", bad)
        assert guest_webhook(RecordingHTTP()).guest_rate_limit == 30, bad
        settings.ig_guest_rate_limit = bad
        assert InstagramWebhook(settings=settings, brain=None, http_client=RecordingHTTP()).guest_rate_limit == 30, bad


def test_guest_rate_limit_message_tells_the_guest_to_try_again_in_an_hour(monkeypatch):
    monkeypatch.setenv("IG_GUEST_RATE_LIMIT", "2")
    monkeypatch.delenv("IG_ALLOWED_SENDER_ID", raising=False)
    turn = [graph_ok(), graph_ok(), groq_reply("Sure thing, sir."), graph_ok(), graph_ok()]
    http = RecordingHTTP(*(turn * 2), graph_ok(), graph_ok(), graph_ok(), graph_ok())
    webhook = guest_webhook(http, models="openai/gpt-oss-20b")
    assert webhook.guest_rate_limit == 2
    for _ in range(2):
        assert asyncio.run(webhook._answer(DirectMessage(sender_id=OTHER_SENDER, text="hello"))) is True

    # The third message in the same hour gets a friendly limit DM and never reaches Groq.
    assert asyncio.run(webhook._answer(DirectMessage(sender_id=OTHER_SENDER, text="hello again"))) is True
    kinds = [post_kind(call) for call in http.calls]
    assert kinds.count(("groq", "openai/gpt-oss-20b")) == 2
    assert kinds[-4:] == [
        ("action", "mark_seen"),
        ("action", "typing_on"),
        ("dm", "You've hit the hourly message limit (2 messages/hour). Please try again in an hour."),
        ("action", "typing_off"),
    ]
    assert http.calls[-2]["json"]["recipient"] == {"id": OTHER_SENDER}
    # The rejected message is not added to the guest history.
    assert len([m for m in webhook._guest_history[OTHER_SENDER] if m["role"] == "user"]) == 2

    # With the default limit the message quotes 30 messages/hour.
    monkeypatch.delenv("IG_GUEST_RATE_LIMIT", raising=False)
    default_http = RecordingHTTP(graph_ok(), graph_ok(), graph_ok(), graph_ok())
    default = guest_webhook(default_http)
    assert default.guest_rate_limit == 30
    default._guest_rate_log[OTHER_SENDER] = deque([time.monotonic()] * 30)
    assert asyncio.run(default._answer(DirectMessage(sender_id=OTHER_SENDER, text="one more"))) is True
    limit_dm = [post_kind(call) for call in default_http.calls]
    assert limit_dm[2] == (
        "dm",
        "You've hit the hourly message limit (30 messages/hour). Please try again in an hour.",
    )
