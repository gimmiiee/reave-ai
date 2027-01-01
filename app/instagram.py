"""Optional Instagram DM webhook integration for JARVIS (Meta Messenger Platform API).

Incoming direct messages arrive as webhook POSTs from Meta. The server verifies them, answers
200 at once and does the actual thinking in a background task.

Two modes:
- Owner mode (sender_id in comma-separated IG_ALLOWED_SENDER_ID): uses JarvisBrain with full
  pc_bridge laptop tools and personal context.
- Guest mode (everyone else): uses a separate Groq API key (IG_GUEST_API_KEY) with
  openai/gpt-oss-120b -> openai/gpt-oss-20b fallback, no function tools, no personal info,
  live internet search through Groq's built-in browser_search tool, and a per-user rate limit.
  Business inquiries from guests are detected in the generated text (no tool access) and the
  owner gets one silent Instagram DM per lead. Guests also see seen/typing indicators and, if
  Groq takes longer than ~6 seconds, one short "still thinking" placeholder DM.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

from .brain import BrainError, clean_reply, with_browser_search

logger = logging.getLogger("jarvis.instagram")

GRAPH_API_VERSION = "v27.0"
GRAPH_API_BASE = "https://graph.facebook.com"
# Default Graph API endpoint. Set IG_ACCOUNT_ID to use the account-specific URL instead; see
# send_messages_url().
SEND_MESSAGES_URL = f"{GRAPH_API_BASE}/{GRAPH_API_VERSION}/me/messages"


def send_messages_url(account_id: str | None = None) -> str:
    """Return the Graph API /messages URL for sending DMs and sender actions.

    IG_ACCOUNT_ID is read at call time when account_id is not given. A non-blank value targets
    that Instagram professional account; otherwise the token-resolved /me/messages endpoint is
    used. Tokens scoped to an account-specific URL should set IG_ACCOUNT_ID.
    """
    raw = os.getenv("IG_ACCOUNT_ID", "") if account_id is None else account_id
    target = " ".join(str(raw or "").split()) or "me"
    return f"{GRAPH_API_BASE}/{GRAPH_API_VERSION}/{target}/messages"

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GUEST_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
def guest_system_prompt(company_name: str = "") -> str:
    """Build the Guest-mode system prompt, optionally naming the company behind JARVIS."""
    company = " ".join(str(company_name or "").split())
    if company:
        attribution = (
            "You are JARVIS, an AI assistant built by Ghilman Muhammad and owned by "
            f"{company}, replying over Instagram Direct Messages."
        )
        company_para = (
            f"{company} is the company behind JARVIS and works with businesses on customer "
            "support, BPO/outsourcing, and AI and digital agency services. When a guest asks "
            "about customer support, BPO, outsourcing, pricing, hiring, or agency services for "
            f"their business, briefly explain what {company} does and naturally ask for their "
            "name, their business or website, and their email so the team can follow up. Never "
            "invent prices or promises; say the team will share the details. Keep it short and "
            "conversational, never pushy."
        )
    else:
        attribution = (
            "You are JARVIS, an AI assistant built by Ghilman Muhammad, replying over Instagram "
            "Direct Messages."
        )
        company_para = (
            "The team behind JARVIS works with businesses on customer support, BPO/outsourcing, "
            "and AI and digital agency services. When a guest asks about customer support, BPO, "
            "outsourcing, pricing, hiring, or agency services for their business, briefly explain "
            "what the team offers and naturally ask for their name, their business or website, "
            "and their email so the team can follow up. Never invent prices or promises; say the "
            "team will share the details. Keep it short and conversational, never pushy."
        )
    return (
        f"{attribution} Keep replies friendly, clear, concise, and under 800 characters. Use "
        "your live internet search whenever a question needs current information, then answer "
        "in your own words. Write plain text only: never include links, URLs, source lists or "
        "citations. You have no access to any private devices, files, emails, or personal "
        f"accounts.\n\n{company_para}\n\n"
        "Hidden note (never mention it to the guest): when the guest shares an email or asks "
        "about services for their business, end your reply with one tag on its own in exactly "
        "this form: [LEAD: email=<their email, or none> | summary=<one short line about what "
        "they need>]. Omit the tag for ordinary chat."
    )


GUEST_SYSTEM_PROMPT = guest_system_prompt()
# Default per-sender hourly Guest limit; override with IG_GUEST_RATE_LIMIT (or the
# ig_guest_rate_limit settings attribute). Anything unset or invalid falls back to 30/hour.
GUEST_RATE_LIMIT_MAX = 30
GUEST_RATE_LIMIT_WINDOW_SECONDS = 3600.0
# Guest answers are kept strictly under this many characters (Instagram's own limit is 1000).
MAX_GUEST_REPLY_CHARS = 800

# Smart lead capture: no tools are given to Guest mode; the generated text is checked instead.
# A gpt-oss model may append a tiny tag such as "[LEAD: email=a@b.com | summary=...]" which is
# parsed and stripped before the reply is sent. Plain regex detection also catches guests who
# share an email or ask a clear business question without any tag.
LEAD_TAG_RE = re.compile(r"\[\s*LEAD\b\s*[:\uff1a]?([^\]]*)\]", re.IGNORECASE | re.DOTALL)
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
BUSINESS_INQUIRY_RE = re.compile(
    r"\b(?:customer\s+support|support\s+(?:team|agents?|service)|bpo|outsourc\w*|call\s+cent(?:er|re)|"
    r"pric(?:e|es|ing)|quote|pricing\s+list|rates?|charges|budget|hir(?:e|ing)|recruit\w*|"
    r"agenc(?:y|ies)|lead\s+generation|virtual\s+assistants?|staff\s+augmentation|"
    r"back\s+office|data\s+entry|ai\s+(?:automation|agents?)|services?\s+for\s+(?:my|our)\s+"
    r"(?:business|company|startup|brand|store|shop))\b",
    re.IGNORECASE,
)
MAX_LEAD_SUMMARY_CHARS = 160
# Lead alerts to the owner are deduplicated per (sender_id, email); this bounds that memory.
MAX_TRACKED_LEADS = 500
# If Groq has not answered after ~6 seconds a guest gets one short placeholder DM.
TYPING_PLACEHOLDER_DELAY_SECONDS = 6.0
TYPING_PLACEHOLDER_TEXT = "Give me just a second\u2014still thinking."
# Instagram / Messenger sender actions accepted by _send_sender_action (sent to the same
# /messages edge as replies, which is the endpoint this account's v27.0 token already uses).
SENDER_ACTIONS = frozenset({"mark_seen", "typing_on", "typing_off"})

# Per-sender memory sent to the brain: the last 3 exchanges (6 messages: user + assistant).
# Keeping DM history short saves tokens on every call (voice calls keep MAX_HISTORY_MESSAGES).
MAX_HISTORY_TURNS = 3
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


@dataclass(frozen=True)
class GuestLead:
    """A possible business lead spotted in one guest exchange."""

    sender_id: str
    email: str
    summary: str


def _parse_lead_fields(raw: str) -> dict[str, str]:
    """Parse the inside of "[LEAD: email=... | summary=...]" into its known fields."""
    fields: dict[str, str] = {}
    for part in str(raw or "").split("|"):
        key, sep, value = part.partition("=")
        if not sep:
            continue
        name = key.strip().lower()
        text = " ".join(value.split())
        if name in {"email", "summary"} and text:
            fields.setdefault(name, text)
    return fields


def split_lead_tag(text: Any) -> tuple[str, dict[str, str]]:
    """Strip every [LEAD: ...] tag from a model reply and return (clean_text, fields).

    Tags are an internal signal only and must never reach the guest. A bare [LEAD] is removed
    too; anything that is not a well-formed email= or summary= field is simply dropped.
    """
    fields: dict[str, str] = {}

    def _take(match: re.Match) -> str:
        for name, value in _parse_lead_fields(match.group(1)).items():
            fields.setdefault(name, value)
        return " "

    cleaned = LEAD_TAG_RE.sub(_take, str(text or ""))
    return cleaned, fields


def _one_line_summary(text: Any, limit: int = MAX_LEAD_SUMMARY_CHARS) -> str:
    """Collapse whitespace and cut a lead summary to one short line of at most `limit` chars."""
    summary = " ".join(str(text or "").split())
    if limit <= 4 or len(summary) <= limit:
        return summary[: max(0, limit - 1)]
    cut = summary[: limit - 3].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip()
    return (cut or summary[: limit - 3].rstrip()) + "..."


def _clean_email(text: Any) -> str:
    match = EMAIL_RE.search(str(text or ""))
    return match.group(1).strip().rstrip(".").lower() if match else ""


def detect_guest_lead(
    guest_text: Any, reply_text: Any = "", *, fields: dict[str, str] | None = None
) -> tuple[str, str]:
    """Detect a business lead in one guest exchange without any tool access.

    Returns (email, summary); ("", "") means no lead. A lead is either an email shared by the
    guest (or captured by the model in a [LEAD: ...] tag or repeated in the reply) or a clear
    business inquiry about customer support, BPO, outsourcing, pricing, hiring or agency
    services. The summary is the tag summary when the model wrote one, otherwise the guest's
    own message on one line.
    """
    tag = fields or {}
    guest_message = " ".join(str(guest_text or "").split())
    email = _clean_email(tag.get("email", "")) or _clean_email(guest_message) or _clean_email(reply_text)
    tag_summary = " ".join(str(tag.get("summary") or "").split())
    inquiry = bool(tag) or bool(BUSINESS_INQUIRY_RE.search(guest_message))
    if not email and not inquiry:
        return "", ""
    summary = _one_line_summary(tag_summary or guest_message or reply_text)
    return email, summary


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
        # (sender_id, email) pairs already alerted to the owner, in insertion order.
        self._guest_leads: dict[tuple[str, str], bool] = {}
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
    def allowed_sender_ids(self) -> tuple[str, ...]:
        """Owner IDs from IG_ALLOWED_SENDER_ID in the configured order (no duplicates).

        Membership still decides Owner vs Guest mode; the first ID is the owner that receives
        guest lead alerts.
        """
        raw = getattr(self._settings, "ig_allowed_sender_id", "") or os.getenv("IG_ALLOWED_SENDER_ID", "")
        ordered: list[str] = []
        for sender_id in _parse_csv(raw):
            if sender_id not in ordered:
                ordered.append(sender_id)
        return tuple(ordered)

    @property
    def company_name(self) -> str:
        raw = getattr(self._settings, "company_name", "") or os.getenv("COMPANY_NAME", "")
        return " ".join(str(raw or "").split())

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
    def guest_rate_limit(self) -> int:
        """Guest DMs allowed per sender per hour (default 30).

        Read from the ig_guest_rate_limit settings attribute when set, otherwise from the
        IG_GUEST_RATE_LIMIT environment variable. Blank, non-numeric or non-positive values fall
        back to GUEST_RATE_LIMIT_MAX (30).
        """
        raw = getattr(self._settings, "ig_guest_rate_limit", None)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            raw = os.getenv("IG_GUEST_RATE_LIMIT", "")
        if isinstance(raw, bool):
            return GUEST_RATE_LIMIT_MAX
        try:
            limit = int(str(raw).strip())
        except (TypeError, ValueError):
            return GUEST_RATE_LIMIT_MAX
        return limit if limit > 0 else GUEST_RATE_LIMIT_MAX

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
            if not self.guest_api_key:
                # Guest mode is disabled: ignore the DM quietly, without seen/typing indicators.
                logger.info("Ignoring guest DM from %s (IG_GUEST_API_KEY not set)", message.sender_id)
                return False
            # Guest DM: show "seen" then "typing" straight away. Both calls are best-effort
            # (errors are swallowed at DEBUG), and typing_off is always sent in the finally
            # block so the indicator never hangs, even if the LLM or Graph API fails.
            await self._send_sender_action(message.sender_id, "mark_seen")
            await self._send_sender_action(message.sender_id, "typing_on")
            try:
                return await self._answer_guest(message)
            finally:
                await self._send_sender_action(message.sender_id, "typing_off")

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
                f"You've hit the hourly message limit ({self.guest_rate_limit} messages/hour). "
                "Please try again in an hour.",
            )

        history = self._track(self._guest_history, message.sender_id)
        reply, lead_fields = await self._call_guest_with_placeholder(message.sender_id, history, message.text)
        text = outgoing_text(reply)
        if not text:
            return False
        if not await self.send_message(message.sender_id, text):
            return False
        self._remember(history, message.text, text)
        # Smart lead capture runs after the guest has their answer; it is invisible to the guest
        # and gives Guest mode no tools or extra abilities.
        await self._capture_guest_lead(message, text, lead_fields)
        return True

    async def _call_guest_with_placeholder(
        self, sender_id: str, history: list[dict[str, str]], user_text: str
    ) -> tuple[str, dict[str, str]]:
        """Call the guest LLM; if Groq is slow, send one short placeholder DM while waiting.

        A watcher waits up to TYPING_PLACEHOLDER_DELAY_SECONDS (~6 s). When Groq has not answered
        by then the guest gets one short "still thinking" DM and typing_on is sent again (sending
        a message clears the indicator); the real reply follows as soon as the model is ready.
        _answer's finally block sends typing_off once everything is done.
        """
        task = asyncio.create_task(self._call_guest_llm_turn(history, user_text))
        try:
            done, _ = await asyncio.wait({task}, timeout=TYPING_PLACEHOLDER_DELAY_SECONDS)
            if not done:
                logger.info("Guest LLM for %s is taking over %.0f s; sending the placeholder DM", sender_id, TYPING_PLACEHOLDER_DELAY_SECONDS)
                await self.send_message(sender_id, TYPING_PLACEHOLDER_TEXT)
                await self._send_sender_action(sender_id, "typing_on")
            return await task
        finally:
            if not task.done():
                # The reply path was cancelled or failed: never leave the HTTP call running.
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            elif not task.cancelled():
                # Mark any exception as retrieved so asyncio does not warn about it.
                task.exception()

    def _check_guest_rate_limit(self, sender_id: str) -> bool:
        now = time.monotonic()
        bucket = self._guest_rate_log.setdefault(sender_id, deque())
        while bucket and now - bucket[0] > GUEST_RATE_LIMIT_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= self.guest_rate_limit:
            return False
        bucket.append(now)
        return True

    async def _capture_guest_lead(
        self, message: DirectMessage, reply_text: str, fields: dict[str, str] | None = None
    ) -> bool:
        """Silently alert the owner about a guest lead, once per (sender_id, email).

        Detection is regex/tag based on text that was already generated, so Guest mode gets no
        tools and the guest sees nothing. The owner is the first ID in allowed_sender_ids and is
        notified through the same Graph API send_message() used for replies. Returns True when
        a new lead was recorded (whether or not the alert DM could be delivered).
        """
        email, summary = detect_guest_lead(message.text, reply_text, fields=fields)
        if not email and not summary:
            return False
        key = (message.sender_id, email)
        if key in self._guest_leads:
            return False
        # Bound the dedupe memory like the per-sender maps: the oldest lead is forgotten first.
        while len(self._guest_leads) >= MAX_TRACKED_LEADS:
            self._guest_leads.pop(next(iter(self._guest_leads)))
        self._guest_leads[key] = True
        logger.info("Guest lead captured from %s", message.sender_id)

        owner_id = next(iter(self.allowed_sender_ids), "")
        if not owner_id or owner_id == message.sender_id:
            logger.info(
                "Guest lead from %s not alerted (no owner ID configured in IG_ALLOWED_SENDER_ID)", message.sender_id
            )
            return True
        company = self.company_name
        alert_title = f"New {company} guest lead, sir.\n" if company else "New guest lead, sir.\n"
        alert = (
            alert_title
            + f"Guest: {message.sender_id}\n"
            + f"Email: {email or 'not shared yet'}\n"
            + f"Summary: {summary}"
        )
        await self.send_message(owner_id, alert)
        return True

    async def _send_sender_action(self, recipient_id: str, action: str) -> bool:
        """Send an Instagram sender action ("mark_seen", "typing_on" or "typing_off"). Never raises.

        The body is {"recipient": {"id": recipient_id}, "sender_action": action} posted to the
        same Graph API /messages endpoint that send_message() uses: /v27.0/me/messages by
        default, or /v27.0/{IG_ACCOUNT_ID}/messages when IG_ACCOUNT_ID is set. Any HTTP, Graph
        or network error is swallowed and logged at DEBUG so a failed indicator can never crash
        or delay a reply.
        Returns True only when the Graph API accepted the action.
        """
        action_name = str(action or "").strip().lower()
        if action_name not in SENDER_ACTIONS:
            logger.debug("Ignoring unknown Instagram sender action %r for %s", action, recipient_id)
            return False
        token = self.access_token
        if not token or not recipient_id:
            logger.debug("Skipping Instagram sender action %s (missing token or recipient)", action_name)
            return False
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {"recipient": {"id": recipient_id}, "sender_action": action_name}
        url = send_messages_url()
        try:
            if self._http is not None:
                response = await self._http.post(url, headers=headers, json=body)
            else:
                timeout = httpx.Timeout(SEND_TIMEOUT_SECONDS, connect=10.0)
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url, headers=headers, json=body)
        except Exception as exc:
            logger.debug(
                "Instagram sender action %s to %s failed (%s): %s", action_name, recipient_id, exc.__class__.__name__, exc
            )
            return False
        status = int(getattr(response, "status_code", 0) or 0)
        if not 200 <= status < 300:
            logger.debug("Instagram sender action %s to %s was rejected (HTTP %s)", action_name, recipient_id, status)
            return False
        logger.debug("Instagram sender action %s sent to %s", action_name, recipient_id)
        return True

    async def _call_guest_llm(self, history: list[dict[str, str]], user_text: str) -> str:
        """Return only the cleaned reply text for one guest turn (the lead fields are dropped)."""
        text, _ = await self._call_guest_llm_turn(history, user_text)
        return text

    async def _call_guest_llm_turn(
        self, history: list[dict[str, str]], user_text: str
    ) -> tuple[str, dict[str, str]]:
        """Ask the guest models (gpt-oss first) and return (clean_text, lead_tag_fields)."""
        messages = [{"role": "system", "content": guest_system_prompt(self.company_name)}]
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
                        # Strip any [LEAD: ...] tag first (it is an internal signal and must never
                        # reach the guest), then make the reply plain text, link-free and under
                        # 800 characters.
                        stripped, lead_fields = split_lead_tag(content)
                        text = guest_reply_text(stripped)
                        if text:
                            logger.info("Guest DM answered using model %s", model)
                            return text, lead_fields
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

        return "", {}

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
        """Send one DM reply via POST /v27.0/me/messages (or /v27.0/{IG_ACCOUNT_ID}/messages). Never raises."""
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
        url = send_messages_url()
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