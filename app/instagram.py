"""Optional Instagram DM webhook integration for JARVIS (Meta Messenger Platform API).

Incoming direct messages arrive as webhook POSTs from Meta. The server verifies them, answers
200 at once and does the actual thinking in a background task.

Two modes:
- Owner mode (sender_id in comma-separated IG_ALLOWED_SENDER_ID): uses JarvisBrain with full
  pc_bridge laptop tools and personal context.
- Guest mode (everyone else): uses a separate Groq API key (IG_GUEST_API_KEY) with
  openai/gpt-oss-120b -> openai/gpt-oss-20b fallback, no function tools, no personal info,
  live internet search through Groq's built-in browser_search tool, and a per-user rate limit.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

from .brain import BrainError, clean_reply, with_browser_search

logger = logging.getLogger("jarvis.instagram")

GRAPH_API_VERSION = "v27.0"
GRAPH_API_BASE = "https://graph.facebook.com"
SEND_MESSAGES_URL = f"{GRAPH_API_BASE}/{GRAPH_API_VERSION}/17841432710248455/messages"

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GUEST_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
GUEST_SYSTEM_PROMPT = (
    "You are JARVIS, an AI assistant built by Ghilman Muhammad and owned by GLIMAY Co., "
    "replying over Instagram Direct Messages. Keep replies friendly, clear, concise, and under "
    "800 characters. Use your live internet search whenever a question needs current "
    "information, then answer in your own words. Write plain text only: never include links, "
    "URLs, source lists or citations. You have no access to any private devices, files, emails, "
    "or personal accounts."
)
GUEST_RATE_LIMIT_MAX = 10
GUEST_RATE_LIMIT_WINDOW_SECONDS = 3600.0
# Guest answers are kept strictly under this many characters (Instagram's own limit is 1000).
MAX_GUEST_REPLY_CHARS = 800

# Per-sender memory sent to the brain: the last 6 exchanges (12 messages: user + assistant).
MAX_HISTORY_TURNS = 6
MAX_TRACKED_SENDERS = 200
# Instagram rejects text messages longer than 1000 characters.
MAX_TEXT_CHARS = 1000
SEND_TIMEOUT_SECONDS = 30.0
SIGNATURE_PREFIX = "sha256="


def _parse_csv(raw: str) -> list[str]:
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


def verify_signature(app_secret: str, raw_body: bytes, signature_header: str | None) -> bool:
    """Check Meta's X-Hub-Signature-256 header: hex HMAC-SHA256 of the raw body, prefixed 'sha256='."""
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
    if not isinstance(value, dict):
        return ""
    raw = value.get("id")
    if raw is None or isinstance(raw, (bool, dict, list)):
        return ""
    return str(raw).strip()


def parse_direct_messages(payload: Any, *, allowed_sender_id: str = "") -> list[DirectMessage]:
    """Extract answerable DMs from a webhook payload (entry[].messaging[]).

    Note: allowed_sender_id is kept for backwards compatibility; when called from
    InstagramWebhook.process(), all non-echo text DMs are returned so Guest mode can handle
    non-owner senders.
    """
    if not isinstance(payload, dict):
        return []
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return []
    allowed_set = set(_parse_csv(allowed_sender_id))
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
            if allowed_set and sender_id not in allowed_set:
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


def guest_reply_text(text: Any, limit: int = MAX_GUEST_REPLY_CHARS) -> str:
    """Clean a guest-mode reply and keep it strictly under `limit` characters (800 by default).

    Even with citation_options disabled the model may still write markdown links, bare URLs,
    emoji or JSON; clean_reply turns the reply into plain prose (dropping URLs and link
    targets, keeping link labels) and any JSON comes back empty. Long answers are cut on a word
    boundary with an ellipsis so the ellipsis is counted inside the limit.
    """
    cleaned = clean_reply(text)
    if limit <= 4 or len(cleaned) < limit:
        return cleaned[: max(0, limit - 1)]
    room = limit - 1 - 3  # leave room for "..." and stay under the limit
    cut = cleaned[:room].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip()
    if not cut:
        cut = cleaned[:room].rstrip()
    return cut + "..."


class InstagramWebhook:
    """Answers Instagram DMs in Owner mode (JARVIS brain) or Guest mode (sandboxed Groq LLM)."""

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
        self._guest_history: dict[str, list[dict[str, str]]] = {}
        self._guest_rate_log: dict[str, deque[float]] = {}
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
    def allowed_sender_ids(self) -> set[str]:
        raw = getattr(self._settings, "ig_allowed_sender_id", "") or os.getenv("IG_ALLOWED_SENDER_ID", "")
        return set(_parse_csv(raw))

    @property
    def guest_api_key(self) -> str:
        raw = getattr(self._settings, "ig_guest_api_key", "") or os.getenv("IG_GUEST_API_KEY", "")
        return str(raw).strip()

    @property
    def guest_models(self) -> list[str]:
        raw = getattr(self._settings, "ig_guest_models", "") or os.getenv("IG_GUEST_MODELS", "")
        parsed = _parse_csv(raw)
        return parsed if parsed else list(DEFAULT_GUEST_MODELS)

    @property
    def enabled(self) -> bool:
        return bool(self.access_token and self.verify_token)

    @property
    def allowed_sender_id(self) -> str:
        return ""
        
    def _is_owner(self, sender_id: str) -> bool:
        return sender_id in self.allowed_sender_ids

    def history_for(self, sender_id: str) -> list[dict[str, str]]:
        return [dict(item) for item in self._history.get(sender_id, [])]

    def verify(self, mode: str, token: str) -> bool:
        expected = self.verify_token
        if not self.enabled or mode != "subscribe" or not token or not expected:
            return False
        return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))

    # ------------------------------------------------------------------ processing
    async def process(self, payload: Any) -> int:
        # Parse all non-echo text DMs; we route Owner vs Guest below.
        messages = parse_direct_messages(payload, allowed_sender_id="")
        if not messages:
            return 0
        sent = 0
        for message in messages:
            if await self._answer(message):
                sent += 1
        return sent

    async def _answer(self, message: DirectMessage) -> bool:
        lock = self._sender_locks.setdefault(message.sender_id, asyncio.Lock())
        async with lock:
            if self._is_owner(message.sender_id):
                return await self._answer_owner(message)
            return await self._answer_guest(message)

    async def _answer_owner(self, message: DirectMessage) -> bool:
        if self._brain is None:
            logger.warning("Owner DM received from %s but no brain is attached", message.sender_id)
            return False
        history = self._track(self._history, message.sender_id)
        try:
            reply = await self._brain.reply([dict(item) for item in history], message.text)
        except BrainError as exc:
            logger.warning("JARVIS could not answer owner DM from %s: %s", message.sender_id, exc)
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Unexpected error while answering owner DM from %s (%s)",
                message.sender_id, exc.__class__.__name__,
            )
            return False
        text = outgoing_text(reply)
        if not text:
            return False
        if not await self.send_message(message.sender_id, text):
            return False
        self._remember(history, message.text, text)
        return True

    async def _answer_guest(self, message: DirectMessage) -> bool:
        if not self.guest_api_key:
            logger.info("Ignoring guest DM from %s (IG_GUEST_API_KEY not set)", message.sender_id)
            return False

        if not self._check_guest_rate_limit(message.sender_id):
            logger.info("Guest DM rate limit reached for %s", message.sender_id)
            return await self.send_message(
                message.sender_id,
                "You've hit the hourly message limit (10 messages/hour). Please try again later.",
            )

        history = self._track(self._guest_history, message.sender_id)
        reply = await self._call_guest_llm(history, message.text)
        text = outgoing_text(reply)
        if not text:
            return False
        if not await self.send_message(message.sender_id, text):
            return False
        self._remember(history, message.text, text)
        return True

    def _check_guest_rate_limit(self, sender_id: str) -> bool:
        now = time.monotonic()
        bucket = self._guest_rate_log.setdefault(sender_id, deque())
        while bucket and now - bucket[0] > GUEST_RATE_LIMIT_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= GUEST_RATE_LIMIT_MAX:
            return False
        bucket.append(now)
        return True

    async def _call_guest_llm(self, history: list[dict[str, str]], user_text: str) -> str:
        messages = [{"role": "system", "content": GUEST_SYSTEM_PROMPT}]
        messages.extend(dict(item) for item in history)
        messages.append({"role": "user", "content": user_text})

        headers = {
            "Authorization": f"Bearer {self.guest_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        for model in self.guest_models:
            # Live internet search through Groq's built-in browser_search (no extra API key),
            # with citations disabled so the DM stays clean. with_browser_search only adds the
            # tool for the gpt-oss models; any other configured guest model stays untouched.
            payload = with_browser_search(
                {
                    "model": model,
                    "messages": messages,
                    "max_tokens": 350,
                },
                model,
            )
            try:
                if self._http is not None:
                    response = await self._http.post(
                        GROQ_CHAT_COMPLETIONS_URL, headers=headers, json=payload
                    )
                else:
                    timeout = httpx.Timeout(SEND_TIMEOUT_SECONDS, connect=10.0)
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        response = await client.post(
                            GROQ_CHAT_COMPLETIONS_URL, headers=headers, json=payload
                        )
            except Exception as exc:
                logger.warning("Guest LLM call failed on %s (%s): %s", model, exc.__class__.__name__, exc)
                continue

            status = int(getattr(response, "status_code", 0) or 0)
            if 200 <= status < 300:
                try:
                    data = response.json()
                    content = data["choices"][0]["message"]["content"]
                    if isinstance(content, str) and content.strip():
                        # Plain text, no link clutter, under 800 characters.
                        text = guest_reply_text(content)
                        if text:
                            logger.info("Guest DM answered using model %s", model)
                            return text
                except Exception as exc:
                    logger.warning("Guest LLM response parse error on %s: %s", model, exc)
                    continue
            else:
                detail = ""
                try:
                    detail = str(response.text)[:200]
                except Exception:
                    pass
                logger.warning("Guest LLM model %s returned HTTP %s: %s", model, status, detail)

        return ""

    def _track(self, store: dict[str, list[dict[str, str]]], sender_id: str) -> list[dict[str, str]]:
        history = store.get(sender_id)
        if history is None:
            while len(store) >= MAX_TRACKED_SENDERS:
                oldest = next(iter(store))
                store.pop(oldest, None)
            history = []
            store[sender_id] = history
        return history

    def _remember(self, history: list[dict[str, str]], user_text: str, reply_text: str) -> None:
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": reply_text})
        limit = self._max_turns * 2
        if len(history) > limit:
            del history[:-limit]

    async def send_message(self, recipient_id: str, text: str) -> bool:
        """Send one DM reply via POST /v27.0/17841432710248455/messages. Never raises."""
        token = self.access_token
        body_text = outgoing_text(text)
        if not token or not body_text or not recipient_id:
            return False
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {"recipient": {"id": recipient_id}, "message": {"text": body_text}}
        try:
            if self._http is not None:
                response = await self._http.post(SEND_MESSAGES_URL, headers=headers, json=body)
            else:
                timeout = httpx.Timeout(SEND_TIMEOUT_SECONDS, connect=10.0)
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(SEND_MESSAGES_URL, headers=headers, json=body)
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