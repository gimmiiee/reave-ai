"""Multi-mailbox email monitoring with IMAP, Groq triage, SMTP sending and announcement calls.

Everything network-facing here is blocking stdlib code (`imaplib.IMAP4_SSL`, `smtplib.SMTP_SSL`
and a synchronous Groq HTTP call). Callers run it on worker threads with `asyncio.to_thread`
— `tools.run_tool` does this for the call-time tools, and `EmailWatcher.tick` does it for the
background loop — so checking or sending mail can never stall a live SIP call.

Configuration comes from `EMAIL_ACCOUNTS_JSON`: a JSON list of mailbox objects

    [{"name": "Work", "imap_host": "imap.example.com", "imap_port": 993,
      "smtp_host": "smtp.example.com", "smtp_port": 465,
      "user": "me@example.com", "pass": "app-password"}]

Ports default to 993 (IMAP) and 465 (SMTP) when omitted. A missing or invalid value simply disables
email features with a log line; it never stops the voice agent from starting.

The watcher polls every 5 minutes. Each unread email from the last 24 hours is triaged once by
Groq and its Message-ID recorded in the `seen_emails` table. When an important email is found,
the line is free and SIP is registered, Groq writes a casual one-sentence opener, the email is
marked seen first (so it can never be announced twice) and an outbound call is placed to
TARGET_SIP_URI with the email context pinned into the call's history. A 10 minute cooldown keeps
a burst of emails from turning into back-to-back calls.
"""

from __future__ import annotations

import asyncio
import email
import html as html_lib
import hashlib
import imaplib
import json
import logging
import os
import re
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from email.header import decode_header
from email.message import EmailMessage
from email.message import Message
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
from typing import Any, Callable

import httpx

from . import memory
from .config import DEFAULT_TARGET_SIP_URI

logger = logging.getLogger("jarvis.email")

DEFAULT_IMAP_PORT = 993
DEFAULT_SMTP_PORT = 465
EMAIL_LOOKBACK_HOURS = 24
MAX_EMAILS_PER_MAILBOX = 25
MAX_BODY_CHARS = 400
MAX_SENDER_CHARS = 140
MAX_SUBJECT_CHARS = 140
MAX_MESSAGE_ID_CHARS = 250
MAX_EMAIL_SUMMARY_CHARS = 240
MAX_EMAIL_OPENER_CHARS = 240
_MESSAGE_ID_RE = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")
MAIL_TIMEOUT_SECONDS = 30.0

EMAIL_POLL_SECONDS = 300.0
EMAIL_COOLDOWN_SECONDS = 600.0

# Small JSON file (default <DATA_DIR>/email_watcher_state.json) holding the Message-IDs already
# seen per mailbox, so a container restart or redeploy never re-alerts on old mail.
DEFAULT_EMAIL_STATE_FILENAME = "email_watcher_state.json"
EMAIL_STATE_VERSION = 1
MAX_STATE_SEEN_IDS = 500

# Automated Google Sign-In / OAuth account data-sharing notices are routine noise. Real Google
# security alerts come from a different address and use different wording, so they still alert.
GOOGLE_DATA_SHARING_SENDER = "noreply-accounts@google.com"
GOOGLE_DATA_SHARING_PHRASES = (
    "you shared some google account data with",
    "shared your account data with",
    "shared account data with",
)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_EMAIL_MODEL = "openai/gpt-oss-20b"

TRIAGE_INSTRUCTION = (
    "You triage incoming email for a personal voice assistant that may phone its user about "
    "important messages. Decide whether this email is important enough to interrupt the user: a "
    "real person writing about something that needs their attention (work, family, bills, "
    "appointments, requests, deadlines, invitations). Ignore promotions, newsletters, marketing, "
    "sales offers, receipts, shipping updates, automated alerts, social media notifications and "
    "other machine-generated noise. Always ignore automated Google \"You shared some Google Account "
    "data with ...\" notifications from noreply-accounts@google.com; they are routine and never "
    "important. Real Google security alerts (suspicious sign-ins, password changes, 2FA disabled, "
    "new unrecognized devices) ARE important. Reply with ONLY a JSON object of the form "
    '{"important": true or false, "summary": "..."} where summary is one short spoken sentence '
    "under 25 words saying who wrote and what they want, with no markdown, links or symbols."
)

_EMAIL_HINT = "Email is not set up yet: EMAIL_ACCOUNTS_JSON is missing or invalid."


# --------------------------------------------------------------------------- configuration
@dataclass(frozen=True)
class EmailAccount:
    name: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    user: str
    password: str = field(repr=False)


def _port(value: Any, default: int) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def parse_email_accounts(raw: str | None = None) -> list[EmailAccount]:
    """Read EMAIL_ACCOUNTS_JSON into EmailAccount objects. Never raises; bad entries are skipped."""
    text = str(os.environ.get("EMAIL_ACCOUNTS_JSON", "") if raw is None else raw).strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        logger.warning("EMAIL_ACCOUNTS_JSON is not valid JSON; email features are disabled")
        return []
    if isinstance(data, dict):
        data = [data]  # tolerate a single account object
    if not isinstance(data, list):
        logger.warning("EMAIL_ACCOUNTS_JSON must be a JSON list of mailbox objects; email features are disabled")
        return []

    accounts: list[EmailAccount] = []
    seen_names: set[str] = set()
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            logger.warning("Skipping EMAIL_ACCOUNTS_JSON entry %d: it is not an object", index)
            continue
        name = " ".join(str(item.get("name") or "").split())
        imap_host = str(item.get("imap_host") or "").strip()
        smtp_host = str(item.get("smtp_host") or imap_host).strip()
        user = str(item.get("user") or "").strip()
        password = str(item.get("pass") if item.get("pass") is not None else (item.get("password") or ""))
        if not (name and imap_host and smtp_host and user and password):
            logger.warning(
                "Skipping EMAIL_ACCOUNTS_JSON entry %d: name, imap_host, smtp_host, user and pass are required",
                index,
            )
            continue
        imap_port = _port(item.get("imap_port"), DEFAULT_IMAP_PORT)
        smtp_port = _port(item.get("smtp_port"), DEFAULT_SMTP_PORT)
        if imap_port is None or smtp_port is None:
            logger.warning("Skipping EMAIL_ACCOUNTS_JSON entry %d: imap_port/smtp_port must be 1-65535", index)
            continue
        if name.lower() in seen_names:
            logger.warning("Skipping EMAIL_ACCOUNTS_JSON entry %d: duplicate mailbox name %s", index, name)
            continue
        seen_names.add(name.lower())
        accounts.append(
            EmailAccount(
                name=name,
                imap_host=imap_host,
                imap_port=imap_port,
                smtp_host=smtp_host,
                smtp_port=smtp_port,
                user=user,
                password=password,
            )
        )
    return accounts


def find_account(mailbox_name: str | None, accounts: list[EmailAccount]) -> EmailAccount | None:
    """Find a configured mailbox by name (case-insensitive), or by its login address."""
    wanted = " ".join(str(mailbox_name or "").split()).lower()
    if not wanted:
        return None
    for account in accounts:
        if account.name.lower() == wanted or account.user.lower() == wanted:
            return account
    return None


# --------------------------------------------------------------------------- system prompt section
_MAILBOX_PROMPT_CACHE: dict[str, str] = {"raw": None, "text": ""}


def _render_mailboxes_prompt(accounts: list[EmailAccount]) -> str:
    """The CONFIGURED MAILBOXES system-prompt section: names and addresses only, never passwords."""
    if not accounts:
        return (
            "CONFIGURED MAILBOXES\n"
            "No email mailboxes are configured yet, so email is not set up. "
            "If the caller asks about email, say so plainly."
        )
    lines = [f"- {_one_line(account.name, 60)}: {_one_line(account.user, 120)}" for account in accounts]
    return (
        "CONFIGURED MAILBOXES\n"
        + "\n".join(lines)
        + '\nThese are the caller\'s own mailboxes, listed as "Name: address". When the caller says '
        '"my Gmail", "my Support mail" or similar, match it to the right mailbox name yourself and never '
        "ask the caller to spell out their own address. Use the mailbox name for check_emails and send_email, "
        "and use the listed address when the caller asks to send something to themselves; do not read the "
        "addresses aloud unless the caller asks."
    )


def format_mailboxes_for_prompt(accounts: list[EmailAccount] | None = None) -> str:
    """Render the CONFIGURED MAILBOXES section from EMAIL_ACCOUNTS_JSON (cached per raw value)."""
    if accounts is not None:
        return _render_mailboxes_prompt(list(accounts))
    raw = os.environ.get("EMAIL_ACCOUNTS_JSON", "")
    if _MAILBOX_PROMPT_CACHE["raw"] != raw:
        _MAILBOX_PROMPT_CACHE["text"] = _render_mailboxes_prompt(parse_email_accounts(raw))
        _MAILBOX_PROMPT_CACHE["raw"] = raw
    return _MAILBOX_PROMPT_CACHE["text"]


# --------------------------------------------------------------------------- fetched email model
@dataclass
class FetchedEmail:
    mailbox: str
    sender: str
    subject: str
    date: str
    message_id: str
    body: str

    def as_record(self) -> dict:
        return {
            "mailbox": self.mailbox,
            "sender": self.sender,
            "subject": self.subject,
            "date": self.date,
            "message_id": self.message_id,
            "body": self.body,
        }


def _one_line(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: max(1, limit - 3)].rstrip() + "..."
    return text


def _utc(now: datetime | None) -> datetime:
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _decode_header_value(value: Any) -> str:
    if not value:
        return ""
    try:
        chunks: list[str] = []
        for data, charset in decode_header(str(value)):
            if isinstance(data, bytes):
                try:
                    chunks.append(data.decode(charset or "utf-8", errors="replace"))
                except LookupError:
                    chunks.append(data.decode("utf-8", errors="replace"))
            else:
                chunks.append(data)
        return " ".join("".join(chunks).split())
    except Exception:
        return " ".join(str(value).split())


def _decode_part(part: Message) -> str:
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        return ""
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return html_lib.unescape(text)


def _extract_plain_body(message: Message) -> str:
    plain = ""
    html = ""
    try:
        if message.is_multipart():
            for part in message.walk():
                if part.is_multipart():
                    continue
                disposition = str(part.get_content_disposition() or "").lower()
                if disposition == "attachment":
                    continue
                content_type = part.get_content_type().lower()
                if content_type == "text/plain" and not plain:
                    plain = _decode_part(part)
                elif content_type == "text/html" and not html:
                    html = _decode_part(part)
        else:
            content_type = message.get_content_type().lower()
            if content_type == "text/html":
                html = _decode_part(message)
            else:
                plain = _decode_part(message)
    except Exception:
        return ""
    text = plain or _html_to_text(html)
    return _one_line(text, MAX_BODY_CHARS)


def _parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def build_fetched_email(
    mailbox: str, message: Message, *, now: datetime | None = None, lookback_hours: int = EMAIL_LOOKBACK_HOURS
) -> FetchedEmail | None:
    """Turn a parsed email into a FetchedEmail, or None when it is older than the lookback window."""
    date_raw = _one_line(message.get("Date"), 120)
    moment = _parse_date(date_raw)
    cutoff = _utc(now) - timedelta(hours=lookback_hours)
    if moment is not None and moment < cutoff:
        return None
    sender = _one_line(_decode_header_value(message.get("From")), MAX_SENDER_CHARS) or "unknown sender"
    subject = _one_line(_decode_header_value(message.get("Subject")), MAX_SUBJECT_CHARS) or "(no subject)"
    message_id = _one_line(message.get("Message-ID"), MAX_MESSAGE_ID_CHARS)
    body = _extract_plain_body(message)
    if not message_id:
        fingerprint = f"{mailbox}|{sender}|{subject}|{date_raw}|{body[:200]}".encode("utf-8", errors="replace")
        message_id = "<synthetic-" + hashlib.sha1(fingerprint).hexdigest() + "@jarvis.local>"
    return FetchedEmail(
        mailbox=mailbox, sender=sender, subject=subject, date=date_raw, message_id=message_id, body=body
    )


# --------------------------------------------------------------------------- IMAP (blocking)
def _first_message_bytes(fetched: Any) -> bytes | None:
    if not isinstance(fetched, (list, tuple)):
        return None
    for item in fetched:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return None


def _fetch_account(
    account: EmailAccount, *, now: datetime | None = None, lookback_hours: int = EMAIL_LOOKBACK_HOURS
) -> tuple[list[FetchedEmail], str | None]:
    """Fetch unread emails from the last lookback window. Returns (emails, error text or None)."""
    current = _utc(now)
    cutoff = current - timedelta(hours=lookback_hours)
    imap: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(account.imap_host, account.imap_port, timeout=MAIL_TIMEOUT_SECONDS)
        imap.login(account.user, account.password)
        imap.select("INBOX", readonly=True)
        # IMAP SINCE only takes a date; search one extra day back and filter precisely on the Date header.
        search_from = (cutoff - timedelta(days=1)).strftime("%d-%b-%Y")
        status, data = imap.search(None, "UNSEEN", "SINCE", search_from)
        if status != "OK" or not data:
            return [], None
        numbers = b" ".join(part for part in data if isinstance(part, (bytes, bytearray))).split()
        found: list[FetchedEmail] = []
        for number in reversed(numbers):  # newest first
            if len(found) >= MAX_EMAILS_PER_MAILBOX:
                break
            try:
                status, fetched = imap.fetch(number, "(BODY.PEEK[])")
            except (imaplib.IMAP4.error, OSError):
                continue
            if status != "OK":
                continue
            raw = _first_message_bytes(fetched)
            if raw is None:
                continue
            try:
                parsed = email.message_from_bytes(raw)
                item = build_fetched_email(account.name, parsed, now=current, lookback_hours=lookback_hours)
            except Exception as exc:
                logger.warning("Skipping unreadable email in mailbox %s (%s)", account.name, exc.__class__.__name__)
                continue
            if item is not None:
                found.append(item)
        return found, None
    except (imaplib.IMAP4.error, ssl.SSLError, OSError, TimeoutError) as exc:
        reason = f"{exc.__class__.__name__}: {exc}"
        logger.warning("IMAP check failed for mailbox %s (%s)", account.name, reason[:200])
        return [], reason
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass


def fetch_unread_emails(
    account: EmailAccount, *, now: datetime | None = None, lookback_hours: int = EMAIL_LOOKBACK_HOURS
) -> list[FetchedEmail]:
    """Unread emails from the last 24 hours for one mailbox, newest first. Never raises."""
    return _fetch_account(account, now=now, lookback_hours=lookback_hours)[0]


# --------------------------------------------------------------------------- Groq triage (blocking)
def _speakable(text: Any) -> str:
    cleaned = " ".join(str(text or "").split())
    cleaned = re.sub(r"(?:https?://|www\.)\S+", " ", cleaned, flags=re.I)
    for marker in ("**", "__", "*", "`", "#"):
        cleaned = cleaned.replace(marker, "")
    cleaned = " ".join(cleaned.split())
    return cleaned.strip(" \"'\u201c\u201d")


def email_fallback_summary(item: FetchedEmail) -> str:
    """One plain sentence used when Groq marks an email important but writes no summary."""
    summary = f"{item.sender} emailed about {item.subject}."
    return _one_line(_speakable(summary), MAX_EMAIL_SUMMARY_CHARS)


def parse_triage(text: Any, item: FetchedEmail) -> dict:
    """Parse the model's JSON answer into {important, summary}. Unreadable output means not important."""
    raw = str(text or "").strip()
    data: Any = None
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            match = re.search(r"\{.*\}", raw, re.S)
            if match:
                try:
                    data = json.loads(match.group(0))
                except ValueError:
                    data = None
    if not isinstance(data, dict):
        return {"important": False, "summary": ""}
    flag = data.get("important")
    if isinstance(flag, bool):
        important = flag
    elif isinstance(flag, str):
        important = flag.strip().lower() in ("true", "yes", "1", "important")
    else:
        important = bool(flag)
    summary = _one_line(_speakable(data.get("summary")), MAX_EMAIL_SUMMARY_CHARS)
    if important and not summary:
        summary = email_fallback_summary(item)
    return {"important": important, "summary": summary}


def email_triage_credentials(settings: Any = None) -> tuple[str, str]:
    """Return (api_key, model) for the email triage classifier.

    Prefers GROQ_EMAIL_API_KEY / GROQ_EMAIL_MODEL (or the matching Settings fields) and falls back
    to GROQ_API_KEY / GROQ_CHAT_MODEL, so background triage can use its own Groq quota without
    competing with live SIP calls.
    """
    if settings is not None:
        key = str(getattr(settings, "groq_email_api_key", "") or "").strip() or str(
            getattr(settings, "groq_api_key", "") or ""
        ).strip()
        chat_model = str(getattr(settings, "groq_email_model", "") or "").strip() or str(
            getattr(settings, "groq_chat_model", "") or ""
        ).strip()
    else:
        key = os.environ.get("GROQ_EMAIL_API_KEY", "").strip() or os.environ.get("GROQ_API_KEY", "").strip()
        chat_model = os.environ.get("GROQ_EMAIL_MODEL", "").strip() or os.environ.get("GROQ_CHAT_MODEL", "").strip()
    return key, chat_model or DEFAULT_EMAIL_MODEL


def is_google_data_sharing_notice(item: FetchedEmail) -> bool:
    """True for automated Google \"You shared some Google Account data with ...\" notifications.

    These are routine Google Sign-In / OAuth sharing receipts from noreply-accounts@google.com.
    Real Google security alerts (suspicious sign-ins, password changes, 2FA disabled, new
    unrecognized devices) use a different sender and wording, so they are never matched here.
    """
    _, address = parseaddr(str(item.sender or ""))
    if address.strip().lower() != GOOGLE_DATA_SHARING_SENDER:
        return False
    haystack = " ".join(f"{item.subject or ''} {item.body or ''}".lower().split())
    return any(phrase in haystack for phrase in GOOGLE_DATA_SHARING_PHRASES)


def triage_email(
    item: FetchedEmail,
    *,
    client: Any = None,
    api_key: str | None = None,
    model: str | None = None,
    url: str | None = None,
) -> dict:
    """Ask Groq whether an email is important and for a one-sentence spoken summary. Never raises.

    Returns {"important", "summary", "ok"}: "ok" is False when the request itself failed (no key,
    network error, non-200 such as a 429, unreadable response), so callers can retry later instead
    of recording a transient failure as "not important".

    `client` is anything with a synchronous `post(url, headers=..., json=...) -> response` method
    (httpx.Client in production, a fake in tests). Explicit `api_key` / `model` arguments win;
    otherwise GROQ_EMAIL_API_KEY / GROQ_EMAIL_MODEL are used, falling back to the main Groq settings.
    """
    fallback = {"important": False, "summary": "", "ok": False}
    if is_google_data_sharing_notice(item):
        # Deterministic pre-filter: routine Google account data-sharing notices never reach Groq
        # and never trigger a call.
        logger.info("Ignoring Google account data-sharing notification in mailbox %s", item.mailbox)
        return {"important": False, "summary": "", "ok": True}
    env_key, env_model = email_triage_credentials()
    key = (api_key if api_key is not None else env_key).strip()
    if not key:
        logger.warning("GROQ_EMAIL_API_KEY / GROQ_API_KEY is not set; email triage is unavailable")
        return fallback
    chat_model = (model or "").strip() or env_model
    payload = {
        "model": chat_model,
        "messages": [
            {"role": "system", "content": TRIAGE_INSTRUCTION},
            {
                "role": "user",
                "content": (
                    f"Mailbox: {item.mailbox}\nFrom: {item.sender}\nSubject: {item.subject}\n"
                    f"Date: {item.date}\n\n{item.body}"
                ),
            },
        ],
        "temperature": 0.0,
        "max_tokens": 180,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "JARVIS-SIP-Agent/1.0",
    }
    try:
        if client is not None:
            response = client.post(url or GROQ_CHAT_URL, headers=headers, json=payload)
        else:
            response = httpx.post(url or GROQ_CHAT_URL, headers=headers, json=payload, timeout=MAIL_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("Email triage request failed (%s): %s", exc.__class__.__name__, exc)
        return fallback
    if getattr(response, "status_code", 0) != 200:
        logger.warning("Email triage failed (HTTP %s)", getattr(response, "status_code", "?"))
        return fallback
    try:
        data = response.json()
    except Exception:
        return fallback
    choices = data.get("choices") if isinstance(data, dict) else None
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        logger.warning("Email triage returned no message content")
        return fallback
    parsed = parse_triage(content, item)
    return {"important": parsed["important"], "summary": parsed["summary"], "ok": True}


def triage_and_record(
    item: FetchedEmail,
    *,
    client: Any = None,
    api_key: str | None = None,
    model: str | None = None,
) -> dict:
    """Return stored triage for an email, or triage it with Groq and record the result. Never raises.

    The returned dict has mailbox, sender, subject, date, message_id, important, summary plus
    "fresh" (Groq was asked just now) and "failed" (that request failed; nothing was recorded, so
    the email stays unseen and the watcher retries it on its next pass).
    """
    base = {
        "message_id": item.message_id,
        "mailbox": item.mailbox,
        "sender": item.sender,
        "subject": item.subject,
        "date": item.date,
        "important": False,
        "summary": "",
        "fresh": False,
        "failed": False,
    }
    try:
        existing = memory.get_seen_email(item.message_id)
    except Exception as exc:
        logger.warning("Could not read seen_emails (%s); continuing without de-duplication", exc.__class__.__name__)
        existing = None
    if existing is not None:
        base.update(important=existing["important"], summary=existing["summary"])
        return base
    result = triage_email(item, client=client, api_key=api_key, model=model)
    base["fresh"] = True
    if not result.get("ok", True):
        base["failed"] = True
        return base
    base.update(important=bool(result["important"]), summary=str(result["summary"] or ""))
    try:
        memory.mark_email_seen(
            item.message_id,
            mailbox=item.mailbox,
            sender=item.sender,
            subject=item.subject,
            email_date=item.date,
            important=bool(result["important"]),
            summary=str(result["summary"] or ""),
        )
    except Exception as exc:
        logger.warning("Could not record email %s in seen_emails (%s)", item.message_id[:80], exc.__class__.__name__)
    return base


# --------------------------------------------------------------------------- tools (blocking helpers)
MAX_LISTED_EMAILS = 5
# Keep a live-call check_emails from competing with the voice conversation for Groq's per-minute
# limit: triage at most this many new emails per call, pausing briefly between requests. Anything
# beyond that is left unseen for the background watcher, which still triages everything.
CHECK_EMAILS_MAX_TRIAGE = 3
CHECK_EMAILS_TRIAGE_PAUSE_SECONDS = 0.8


def check_emails_text(
    mailbox_name: str | None = None, *, accounts: list[EmailAccount] | None = None, now: datetime | None = None,
    client: Any = None,
) -> str:
    """Answer "Any important emails?": unread mail from the last 24 h, triaged with Groq. Never raises.

    Runs during a live call, so it is deliberately gentle with Groq: at most
    CHECK_EMAILS_MAX_TRIAGE new emails are triaged per call with a short pause between requests,
    and the rest are left unseen for the background watcher (which triages everything). A triage
    request that fails (for example a 429) is not recorded as "not important" either; those emails
    stay unseen and are retried on the watcher's next pass. Already-seen emails reuse their stored
    triage without any Groq request.
    """
    available = parse_email_accounts() if accounts is None else list(accounts)
    if not available:
        return _EMAIL_HINT
    wanted = " ".join(str(mailbox_name or "").split())
    if wanted:
        account = find_account(wanted, available)
        if account is None:
            names = ", ".join(item.name for item in available)
            return f"No mailbox named {wanted} is configured. Configured mailboxes: {names}."
        targets = [account]
    else:
        targets = available

    important: list[dict] = []
    checked = 0
    failed: list[str] = []
    triaged = 0  # Groq triage requests made by this check_emails call
    pending = 0  # new emails left unseen for the background watcher (cap reached or triage failed)
    stop_triage = False
    for account in targets:
        emails, error = _fetch_account(account, now=now)
        if error is not None:
            failed.append(account.name)
            continue
        checked += 1
        for item in emails:
            try:
                already_seen = memory.is_email_seen(item.message_id)
            except Exception:
                already_seen = False
            if not already_seen:
                if stop_triage or triaged >= CHECK_EMAILS_MAX_TRIAGE:
                    pending += 1
                    continue
                if triaged:
                    time.sleep(CHECK_EMAILS_TRIAGE_PAUSE_SECONDS)
                triaged += 1
            result = triage_and_record(item, client=client)
            if result.get("failed"):
                # A 429 or an outage: ask Groq no more during this call, leave this and the rest
                # unseen and never record a failure as "not important".
                pending += 1
                stop_triage = True
                continue
            if result["important"]:
                important.append(result)

    scope = f"the {targets[0].name} mailbox" if len(targets) == 1 else "your mailboxes"
    pending_note = ""
    if pending == 1:
        pending_note = (
            " 1 more new email arrived just now and has not been checked yet; it will be checked again shortly."
        )
    elif pending > 1:
        pending_note = (
            f" {pending} more new emails arrived just now and have not been checked yet; "
            "they will be checked again shortly."
        )
    if not important:
        if checked == 0 and failed:
            return "I couldn't check " + ", ".join(failed) + " right now; the mail server did not respond."
        text = f"No important unread emails in {scope} in the last 24 hours, sir." + pending_note
        if failed:
            text += " I could not check the " + ", ".join(failed) + " mailbox right now."
        return text

    lines: list[str] = []
    for index, row in enumerate(important[:MAX_LISTED_EMAILS], start=1):
        where = f" ({row['mailbox']})" if len(targets) > 1 else ""
        summary = row["summary"] or email_fallback_summary(
            FetchedEmail(row["mailbox"], row["sender"], row["subject"], row["date"], row["message_id"], "")
        )
        lines.append(f"{index}. From {row['sender']}{where}: {summary.rstrip(' .')}")
    extra = len(important) - len(lines)
    tail = f" Plus {extra} more." if extra > 0 else ""
    noun = "email" if len(important) == 1 else "emails"
    text = f"{len(important)} important unread {noun} in {scope}: " + " | ".join(lines) + "." + tail + pending_note
    if failed:
        text += " I could not check the " + ", ".join(failed) + " mailbox right now."
    return text


def _valid_address(value: str) -> str | None:
    text = " ".join(str(value or "").split())
    if not text or any(ch in text for ch in "\r\n,;") or len(text) > 254:
        return None
    _, address = parseaddr(text)
    address = address.strip()
    local, sep, domain = address.rpartition("@")
    if not sep or not local or not domain or " " in address or "." not in domain:
        return None
    if any(ch in local for ch in '<>()[]\\"'):
        return None
    return address


def send_email_text(
    mailbox_name: str,
    to_address: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    *,
    accounts: list[EmailAccount] | None = None,
) -> str:
    """Send a new email or a reply from a configured mailbox via SMTP_SSL. Never raises."""
    available = parse_email_accounts() if accounts is None else list(accounts)
    if not available:
        return _EMAIL_HINT
    wanted = " ".join(str(mailbox_name or "").split())
    if not wanted:
        if len(available) == 1:
            account = available[0]
        else:
            names = ", ".join(item.name for item in available)
            return f"Tell me which mailbox to send from: {names}."
    else:
        account = find_account(wanted, available)
        if account is None:
            names = ", ".join(item.name for item in available)
            return f"No mailbox named {wanted} is configured. Configured mailboxes: {names}."

    recipient = _valid_address(to_address)
    if recipient is None:
        return f"I couldn't send that: the recipient address {_one_line(to_address, 80) or '(blank)'} doesn't look valid."
    subject_text = _one_line(subject, 180) or "(no subject)"
    body_text = str(body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body_text:
        return "I couldn't send that: the email body is empty."
    if len(body_text) > 12000:
        body_text = body_text[:12000].rstrip() + "..."

    reply_to = _one_line(in_reply_to, MAX_MESSAGE_ID_CHARS)
    if reply_to:
        if not (reply_to.startswith("<") and reply_to.endswith(">")):
            reply_to = f"<{reply_to}>"
        if not _MESSAGE_ID_RE.fullmatch(reply_to):
            # Not a plain message id (spaces, extra angle brackets, header-like text): send as a new
            # email instead of letting the mail library re-parse or fold a malformed header.
            logger.warning("Ignoring invalid in_reply_to message id for mailbox %s", account.name)
            reply_to = ""

    message = EmailMessage()
    message["From"] = account.user
    message["To"] = recipient
    message["Subject"] = subject_text
    message["Date"] = formatdate(localtime=True)
    domain = account.user.rpartition("@")[2] or None
    message["Message-ID"] = make_msgid(domain=domain)
    if reply_to:
        message["In-Reply-To"] = reply_to
        message["References"] = reply_to
    message.set_content(body_text)

    try:
        with smtplib.SMTP_SSL(
            account.smtp_host, account.smtp_port, timeout=MAIL_TIMEOUT_SECONDS, context=ssl.create_default_context()
        ) as smtp:
            smtp.login(account.user, account.password)
            smtp.send_message(message)
    except (smtplib.SMTPException, ssl.SSLError, OSError, TimeoutError) as exc:
        logger.warning("SMTP send failed for mailbox %s (%s): %s", account.name, exc.__class__.__name__, exc)
        return f"I couldn't send that email right now ({exc.__class__.__name__}); the mail server did not accept it."
    logger.info("Sent email from mailbox %s to %s", account.name, recipient)
    kind = "reply" if reply_to else "email"
    return f"Sent the {kind} to {recipient} from the {account.name} mailbox: {subject_text}."


# --------------------------------------------------------------------------- announcement opener
def email_fallback_opener(mailbox: str, sender: str, summary: str) -> str:
    """Casual one-line opener used when Groq cannot write one."""
    box = _one_line(mailbox, 40) or "inbox"
    who = _one_line(sender, 60) or "someone"
    gist = _one_line(_speakable(summary), 160).rstrip(".")
    if gist:
        line = f"Quick heads-up, sir, from your {box} mailbox: {gist}."
    else:
        line = f"Quick heads-up, sir: you have an important email from {who} in your {box} mailbox."
    return _one_line(line, MAX_EMAIL_OPENER_CHARS)


# --------------------------------------------------------------------------- background watcher loop
class EmailWatcher:
    """Polls every configured mailbox every 5 minutes and calls the caller for important mail."""

    def __init__(
        self,
        *,
        settings: Any,
        sip: Any,
        brain: Any = None,
        accounts: list[EmailAccount] | None = None,
        interval: float = EMAIL_POLL_SECONDS,
        cooldown: float = EMAIL_COOLDOWN_SECONDS,
        now: Callable[[], datetime] | None = None,
        triage_client: Any = None,
        state_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self._settings = settings
        self._sip = sip
        self._brain = brain
        self._accounts = list(accounts) if accounts is not None else parse_email_accounts()
        self.interval = max(0.05, float(interval))
        self.cooldown = max(0.0, float(cooldown))
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._triage_client = triage_client
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._last_call_at: datetime | None = None
        # Persistent seen-state: message IDs already handled (or recorded during the startup
        # baseline) per mailbox. Keeping it on disk stops a restart or redeploy from dialling
        # about mail that was already seen; without the file the first poll baselines instead.
        self._state_path = (
            Path(state_path)
            if state_path is not None
            else self._default_state_path(settings)
        )
        self._state = self._load_state()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def accounts(self) -> list[EmailAccount]:
        return list(self._accounts)

    @property
    def state_path(self) -> Path:
        return self._state_path

    @staticmethod
    def _default_state_path(settings: Any) -> Path:
        explicit = getattr(settings, "email_state_path", None)
        if explicit:
            return Path(explicit)
        data_dir = getattr(settings, "data_dir", None) or "./data"
        return Path(data_dir) / DEFAULT_EMAIL_STATE_FILENAME

    # ------------------------------------------------------------------ persistent seen state
    def _load_state(self) -> dict:
        path = self._state_path
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"version": EMAIL_STATE_VERSION, "mailboxes": {}}
        except OSError as exc:
            logger.warning(
                "Could not read email watcher state %s (%s); falling back to a startup baseline",
                path, exc.__class__.__name__,
            )
            return {"version": EMAIL_STATE_VERSION, "mailboxes": {}}
        try:
            data = json.loads(text)
        except ValueError:
            logger.warning(
                "Email watcher state %s is not valid JSON; falling back to a startup baseline", path
            )
            return {"version": EMAIL_STATE_VERSION, "mailboxes": {}}
        if not isinstance(data, dict) or not isinstance(data.get("mailboxes"), dict):
            logger.warning(
                "Email watcher state %s has an unexpected shape; falling back to a startup baseline", path
            )
            return {"version": EMAIL_STATE_VERSION, "mailboxes": {}}
        mailboxes: dict[str, dict] = {}
        for name, entry in data["mailboxes"].items():
            if not isinstance(entry, dict):
                continue
            raw_seen = entry.get("seen")
            seen: list[str] = []
            if isinstance(raw_seen, list):
                for value in raw_seen:
                    if isinstance(value, str) and value.strip() and value not in seen:
                        seen.append(value)
            mailboxes[str(name)] = {
                "seen": seen[-MAX_STATE_SEEN_IDS:],
                "baseline_at": str(entry.get("baseline_at") or ""),
                "last_alerted_at": entry.get("last_alerted_at") or None,
            }
        return {"version": EMAIL_STATE_VERSION, "mailboxes": mailboxes}

    def _save_state(self) -> bool:
        """Write the state file atomically (temp file + replace). Never raises."""
        path = self._state_path
        tmp = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, path)
            return True
        except OSError as exc:
            logger.warning(
                "Could not save email watcher state to %s (%s); old mail stays suppressed only in memory",
                path, exc.__class__.__name__,
            )
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def _mailbox_state(self, name: str) -> dict:
        mailboxes = self._state.setdefault("mailboxes", {})
        entry = mailboxes.get(name)
        if not isinstance(entry, dict):
            entry = {"seen": [], "baseline_at": "", "last_alerted_at": None}
            mailboxes[name] = entry
        if not isinstance(entry.get("seen"), list):
            entry["seen"] = []
        return entry

    def _is_baselined(self, name: str) -> bool:
        entry = self._state.get("mailboxes", {}).get(name)
        return isinstance(entry, dict) and bool(entry.get("baseline_at"))

    def _is_known(self, mailbox: str, message_id: str) -> bool:
        entry = self._state.get("mailboxes", {}).get(mailbox)
        return isinstance(entry, dict) and message_id in entry.get("seen", [])

    def _remember_seen(self, mailbox: str, message_id: str, *, save: bool = True) -> None:
        if not message_id:
            return
        entry = self._mailbox_state(mailbox)
        if message_id in entry["seen"]:
            return
        entry["seen"].append(message_id)
        if len(entry["seen"]) > MAX_STATE_SEEN_IDS:
            del entry["seen"][: len(entry["seen"]) - MAX_STATE_SEEN_IDS]
        if save:
            self._save_state()

    async def _baseline_mailbox(self, account: EmailAccount, now: datetime) -> bool:
        """Record the mailbox's current unread mail as seen without triaging, calling or alerting.

        Runs once per mailbox when there is no saved state (first start, wiped data volume or
        corrupt/missing state file). Returns False when the mailbox could not be read; it then
        stays unbaselined and is retried on the next tick, and is never alerted on meanwhile.
        """
        try:
            fetched, error = await asyncio.to_thread(_fetch_account, account, now=now)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Startup baseline check failed for mailbox %s (%s); will retry on the next tick",
                account.name, exc.__class__.__name__,
            )
            return False
        if error is not None:
            logger.warning(
                "Startup baseline check failed for mailbox %s (%s); will retry on the next tick",
                account.name, error[:200],
            )
            return False
        for item in fetched:
            try:
                await asyncio.to_thread(
                    memory.mark_email_seen,
                    item.message_id,
                    mailbox=item.mailbox,
                    sender=item.sender,
                    subject=item.subject,
                    email_date=item.date,
                    important=False,
                    summary="",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Could not record baseline email %s in seen_emails (%s)",
                    item.message_id[:80], exc.__class__.__name__,
                )
            self._remember_seen(account.name, item.message_id, save=False)
        entry = self._mailbox_state(account.name)
        entry["baseline_at"] = now.isoformat(timespec="seconds")
        self._save_state()
        logger.info(
            "Startup baseline for mailbox %s: recorded %d existing unread email(s) as seen without calling",
            account.name, len(fetched),
        )
        return True

    def start(self) -> None:
        """Start the background loop on the running event loop (idempotent)."""
        if self.running:
            return
        self._stopping = False
        self._task = asyncio.create_task(self.run(), name="jarvis-email-watcher")

    async def stop(self) -> None:
        """Stop the background loop and wait for it to finish."""
        self._stopping = True
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def run(self) -> None:
        if not self._accounts:
            logger.info("Email watcher not started: no mailboxes configured")
            return
        logger.info(
            "Email watcher started (checking every %g s, cooldown %g s, mailboxes: %s)",
            self.interval, self.cooldown, ", ".join(account.name for account in self._accounts),
        )
        while not self._stopping:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - tick() already guards; keep the loop alive regardless
                logger.exception("Email check failed; will try again on the next tick")
            try:
                await asyncio.sleep(self.interval)
            except asyncio.CancelledError:
                return

    def _in_cooldown(self, now: datetime) -> bool:
        if self._last_call_at is None or self.cooldown <= 0:
            return False
        return (now - self._last_call_at).total_seconds() < self.cooldown

    async def tick(self) -> FetchedEmail | None:
        """Check every mailbox once. Returns the announced email, or None when nothing was called."""
        if not self._accounts:
            return None
        now = _utc(self._now())
        # First run for any mailbox without saved state: baseline its current unread mail as seen
        # so a restart or redeploy never re-alerts on old emails. Baseline itself never calls.
        for account in self._accounts:
            if not self._is_baselined(account.name):
                await self._baseline_mailbox(account, now)
        if bool(getattr(self._sip, "call_active", False)):
            return None
        if not bool(getattr(self._sip, "registered", False)):
            return None
        if self._in_cooldown(now):
            return None
        triage_key, triage_model = email_triage_credentials(self._settings)

        # Check mailboxes in order; stop as soon as one important email earns the call. Every email
        # we look at is recorded as seen (with its triage result) so it is never announced or
        # triaged a second time, even if the call itself cannot be placed right now.
        for account in self._accounts:
            if not self._is_baselined(account.name):
                # The startup baseline for this mailbox has not succeeded yet; never alert on mail
                # we could not baseline first.
                continue
            try:
                fetched, _error = await asyncio.to_thread(_fetch_account, account, now=now)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Email check failed for mailbox %s (%s)", account.name, exc.__class__.__name__)
                continue
            for item in fetched:
                if self._is_known(account.name, item.message_id):
                    continue
                try:
                    seen = await asyncio.to_thread(memory.is_email_seen, item.message_id)
                except Exception as exc:
                    logger.warning(
                        "Could not read seen_emails (%s); skipping this tick", exc.__class__.__name__
                    )
                    return None
                if seen:
                    # Seen before (for example by check_emails or an older run): keep it in the
                    # persistent watcher state too so a restart stays quiet about it.
                    self._remember_seen(account.name, item.message_id)
                    continue
                try:
                    result = await asyncio.to_thread(
                        triage_and_record,
                        item,
                        client=self._triage_client,
                        api_key=triage_key,
                        model=triage_model,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Email triage failed for mailbox %s (%s)", account.name, exc.__class__.__name__)
                    continue
                if result.get("failed"):
                    # Transient Groq failure (for example a 429): leave this and the remaining emails
                    # unseen so the next poll retries them instead of losing an important email.
                    logger.warning(
                        "Email triage for mailbox %s did not complete; leaving the email for the next check",
                        account.name,
                    )
                    return None
                # Record the handled Message-ID in the persistent state file so it survives restarts.
                self._remember_seen(account.name, item.message_id)
                if not result.get("important"):
                    continue
                if bool(getattr(self._sip, "call_active", False)) or not bool(
                    getattr(self._sip, "registered", False)
                ):
                    return None  # the line filled up mid-check; this email stays recorded, no call
                announced = await self._announce(result, now)
                return item if announced else None
        return None

    async def _announce(self, record: dict, now: datetime) -> bool:
        """Write the opener and place the announcement call for one important email."""
        summary = str(record.get("summary") or "")
        mailbox = str(record.get("mailbox") or "")
        sender = str(record.get("sender") or "")
        subject = str(record.get("subject") or "")
        opener = ""
        if self._brain is not None:
            try:
                opener = await self._brain.compose_email_opener(
                    summary, mailbox=mailbox, sender=sender, subject=subject
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Email opener generation failed (%s); using the plain fallback", exc.__class__.__name__
                )
                opener = ""
        opener = " ".join(str(opener or "").split()) or email_fallback_opener(mailbox, sender, summary)

        target = str(
            getattr(self._settings, "target_sip_uri", "")
            or getattr(self._settings, "user_sip_uri", "")
            or DEFAULT_TARGET_SIP_URI
        )
        try:
            self._sip.place_call(target, opener, email_context=record)
        except Exception as exc:
            logger.warning(
                "Could not place the call for the email from %s (%s): %s",
                sender, exc.__class__.__name__, exc,
            )
            return False
        self._last_call_at = now
        if mailbox:
            self._mailbox_state(mailbox)["last_alerted_at"] = now.isoformat(timespec="seconds")
            self._save_state()
        logger.info(
            "Important email in %s from %s placed an outbound call to %s: %s",
            mailbox, sender, target, opener[:160],
        )
        return True
