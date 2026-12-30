"""Optional Instagram DM webhook integration for JARVIS (Meta Messenger Platform API).

Incoming direct messages arrive as webhook POSTs from Meta. The server verifies them, answers
200 at once and does the actual thinking in a background task through the same JarvisBrain used
by SIP calls, so the pc_bridge laptop tools and the Groq model fallback chain are shared. Replies
go back out over the Graph API with a permanent system-user access token.

Configuration comes from IG_ACCESS_TOKEN (send), IG_VERIFY_TOKEN (GET verification),
IG_APP_SECRET (optional X-Hub-Signature-256 check) and IG_ALLOWED_SENDER_ID (optional, restrict
who may trigger JARVIS). When IG_ACCESS_TOKEN or IG_VERIFY_TOKEN is missing the integration is
disabled cleanly and SIP calls are unaffected.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from .brain import BrainError

logger = logging.getLogger("jarvis.instagram")

GRAPH_API_VERSION = "v25.0"
GRAPH_API_BASE = "https://graph.facebook.com"
SEND_MESSAGES_URL = f"{GRAPH_API_BASE}/{GRAPH_API_VERSION}/me/messages"

# Per-sender memory sent to the brain: the last 6 exchanges (12 messages: user + assistant).
MAX_HISTORY_TURNS = 6
# Upper bound on remembered senders (oldest idle conversation is dropped first). With
# IG_ALLOWED_SENDER_ID set there is only ever one sender in this map.
MAX_TRACKED_SENDERS = 200
# Instagram rejects text messages longer than 1000 characters.
MAX_TEXT_CHARS = 1000
SEND_TIMEOUT_SECONDS = 30.0
SIGNATURE_PREFIX = "sha256="


def verify_signature(app_secret: str, raw_body: bytes, signature_header: str | None) -> bool:
    """Check Meta's X-Hub-Signature-256 header: hex HMAC-SHA256 of the raw body, prefixed 'sha256='.

    Returns True when no app secret is configured (signature checking is optional), otherwise
    only for an exact match against the raw request bytes.
    """
    secret = str(app_secret or "").strip()
    if not secret:
        return True
    provided = str(signature_header or "").strip()
    if not provided.lower().startswith(SIGNATURE_PREFIX):
        return False
    provided_hex = provided[len(SIGNATURE_PREFIX):].strip().lower()
    expected_hex = hmac.new(secret.encode("utf-8"), raw_body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_hex, provided_hex)


@dataclass(frozen=True)
class DirectMessage:
    """One incoming Instagram DM event worth answering."""

    sender_id: str
    text: str
    recipient_id: str = ""
    message_id: str = ""


def _as_id(value: Any) -> str:
    """Read an Instagram-scoped ID from a {"id": ...} object; anything else is treated as missing."""
    if not isinstance(value, dict):
        return ""
    raw = value.get("id")
    if raw is None or isinstance(raw, (bool, dict, list)):
        return ""
    return str(raw).strip()


def parse_direct_messages(payload: Any, *, allowed_sender_id: str = "") -> list[DirectMessage]:
    """Extract answerable DMs from a webhook payload (entry[].messaging[]).

    Ignores events without a text message (reads, reactions, attachments-only, malformed items),
    echoes of the bot's own outgoing messages (is_echo), anything from a sender other than
    allowed_sender_id when that is set, and duplicate events with the same mid.
    """
    if not isinstance(payload, dict):
        return []
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return []
    allowed = str(allowed_sender_id or "").strip()
    messages: list[DirectMessage] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        events = entry.get("messaging")
        if not isinstance(events, list):
            continue
        for event in events:
            if not isinstance(event, dict):
                continue
            sender_id = _as_id(event.get("sender"))
            if not sender_id:
                continue
            if allowed and sender_id != allowed:
                continue
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            if message.get("is_echo"):
                continue
            text = message.get("text")
            if not isinstance(text, str):
                continue
            text = " ".join(text.split())
            if not text:
                continue
            mid = str(message.get("mid") or "").strip()
            if mid:
                key = (sender_id, mid)
                if key in seen:
                    continue
                seen.add(key)
            messages.append(
                DirectMessage(
                    sender_id=sender_id,
                    text=text,
                    recipient_id=_as_id(event.get("recipient")),
                    message_id=mid,
                )
            )
    return messages


def outgoing_text(text: Any, limit: int = MAX_TEXT_CHARS) -> str:
    """Normalise a reply for Instagram and cut it cleanly at the 1000 character limit."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned[: max(1, limit - 3)].rstrip()
    return cut + "..."


class InstagramWebhook:
    """Answers Instagram DMs through JARVIS's brain and sends the replies over the Graph API."""

    def __init__(
        self,
        *,
        settings: Any,
        brain: Any = None,
        http_client: Any = None,
        max_turns: int = MAX_HISTORY_TURNS,
    ) -> None:
        self._settings = settings
        self._brain = brain
        self._http = http_client
        self._max_turns = max(1, int(max_turns))
        self._history: dict[str, list[dict[str, str]]] = {}
        self._sender_locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ configuration views
    @property
    def access_token(self) -> str:
        return str(getattr(self._settings, "ig_access_token", "") or "").strip()

    @property
    def verify_token(self) -> str:
        return str(getattr(self._settings, "ig_verify_token", "") or "").strip()

    @property
    def app_secret(self) -> str:
        return str(getattr(self._settings, "ig_app_secret", "") or "").strip()

    @property
    def allowed_sender_id(self) -> str:
        return str(getattr(self._settings, "ig_allowed_sender_id", "") or "").strip()

    @property
    def enabled(self) -> bool:
        """Both the sending token and the webhook verify token are needed to run Instagram."""
        return bool(self.access_token and self.verify_token)

    def history_for(self, sender_id: str) -> list[dict[str, str]]:
        """A copy of the stored conversation for one sender."""
        return [dict(item) for item in self._history.get(sender_id, [])]

    def verify(self, mode: str, token: str) -> bool:
        """True when a GET /webhook/instagram request matches IG_VERIFY_TOKEN and hub.mode=subscribe."""
        expected = self.verify_token
        if not self.enabled or mode != "subscribe" or not token or not expected:
            return False
        return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))

    # ------------------------------------------------------------------ processing
    async def process(self, payload: Any) -> int:
        """Answer every eligible DM in a webhook payload. Returns the number of replies sent."""
        messages = parse_direct_messages(payload, allowed_sender_id=self.allowed_sender_id)
        if not messages:
            return 0
        if self._brain is None:
            logger.warning("Instagram DM received but no brain is attached; ignoring %d message(s)", len(messages))
            return 0
        sent = 0
        for message in messages:
            if await self._answer(message):
                sent += 1
        return sent

    async def _answer(self, message: DirectMessage) -> bool:
        # One lock per sender keeps back-to-back DMs in order and their history consistent.
        history = self._track(message.sender_id)
        lock = self._sender_locks.setdefault(message.sender_id, asyncio.Lock())
        async with lock:
            try:
                reply = await self._brain.reply([dict(item) for item in history], message.text)
            except BrainError as exc:
                logger.warning("JARVIS could not answer an Instagram DM from %s: %s", message.sender_id, exc)
                return False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Unexpected error while answering an Instagram DM from %s (%s)",
                    message.sender_id, exc.__class__.__name__,
                )
                return False
            text = outgoing_text(reply)
            if not text:
                logger.warning("JARVIS produced no text for an Instagram DM from %s", message.sender_id)
                return False
            if not await self.send_message(message.sender_id, text):
                return False
            self._remember(history, message.text, text)
            return True

    def _track(self, sender_id: str) -> list[dict[str, str]]:
        """Return this sender's history list, making room first if too many senders are tracked."""
        history = self._history.get(sender_id)
        if history is None:
            while len(self._history) >= MAX_TRACKED_SENDERS:
                oldest = next(iter(self._history))
                self._history.pop(oldest, None)
                self._sender_locks.pop(oldest, None)
            history = []
            self._history[sender_id] = history
        return history

    def _remember(self, history: list[dict[str, str]], user_text: str, reply_text: str) -> None:
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": reply_text})
        limit = self._max_turns * 2
        if len(history) > limit:
            del history[:-limit]

    async def send_message(self, recipient_id: str, text: str) -> bool:
        """Send one DM reply via POST /v25.0/me/messages. Never raises; returns True on 2xx."""
        token = self.access_token
        body_text = outgoing_text(text)
        if not token or not body_text or not recipient_id:
            return False
        url = SEND_MESSAGES_URL
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {"recipient": {"id": recipient_id}, "message": {"text": body_text}}
        try:
            if self._http is not None:
                response = await self._http.post(url, headers=headers, json=body)
            else:
                timeout = httpx.Timeout(SEND_TIMEOUT_SECONDS, connect=10.0)
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url, headers=headers, json=body)
        except Exception as exc:
            logger.warning(
                "Instagram reply to %s failed (%s): %s", recipient_id, exc.__class__.__name__, exc
            )
            return False
        status = int(getattr(response, "status_code", 0) or 0)
        if not 200 <= status < 300:
            detail = ""
            try:
                detail = str(response.text)[:300]
            except Exception:
                pass
            logger.warning("Instagram reply to %s was rejected (HTTP %s): %s", recipient_id, status, detail)
            return False
        logger.info("Instagram reply sent to %s (%d characters)", recipient_id, len(body_text))
        return True
