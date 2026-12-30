from __future__ import annotations

import asyncio
import imaplib
import json
import os
import smtplib
import sqlite3
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import pytest

from app import email_watcher, memory
from app.email_watcher import (
    CHECK_EMAILS_MAX_TRIAGE,
    CHECK_EMAILS_TRIAGE_PAUSE_SECONDS,
    EMAIL_COOLDOWN_SECONDS,
    EMAIL_POLL_SECONDS,
    EmailAccount,
    EmailWatcher,
    FetchedEmail,
    check_emails_text,
    email_fallback_opener,
    find_account,
    format_mailboxes_for_prompt,
    is_google_data_sharing_notice,
    parse_email_accounts,
    parse_triage,
    send_email_text,
    triage_and_record,
    triage_email,
)
from conftest import make_settings, wait_until

UTC = timezone.utc
NOW = datetime(2026, 12, 29, 14, 0, tzinfo=UTC)  # 7:00 PM PKT


@pytest.fixture(autouse=True)
def _isolated_email_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("EMAIL_STATE_PATH", str(tmp_path / "email_watcher_state.json"))
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    monkeypatch.setenv("GROQ_CHAT_MODEL", "openai/gpt-oss-20b")
    monkeypatch.delenv("GROQ_EMAIL_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_EMAIL_MODEL", raising=False)
    monkeypatch.delenv("EMAIL_ACCOUNTS_JSON", raising=False)
    FakeIMAP.inboxes = {}
    FakeIMAP.instances = []
    FakeSMTP.instances = []


# --------------------------------------------------------------------------- fakes
class FakeIMAP:
    inboxes: dict[str, dict] = {}  # host -> {"messages": {b"1": raw}, "login_error": ..., "search_error": ...}
    instances: list["FakeIMAP"] = []

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        conf = FakeIMAP.inboxes.get(host, {})
        self.messages = dict(conf.get("messages", {}))
        numbers = conf.get("numbers")
        self.numbers = list(numbers) if numbers is not None else sorted(self.messages)
        self.login_error = conf.get("login_error")
        self.search_error = conf.get("search_error", conf.get("login_error"))
        self.login_args = None
        self.selected = None
        self.search_args = None
        self.fetch_args = []
        self.logged_out = False
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        self.login_args = (user, password)
        if self.login_error is not None:
            raise self.login_error
        return ("OK", [b"Logged in"])

    def select(self, mailbox="INBOX", readonly=False):
        self.selected = (mailbox, readonly)
        return ("OK", [b"1"])

    def search(self, charset, *criteria):
        self.search_args = (charset, *criteria)
        if self.search_error is not None:
            raise self.search_error
        if not self.numbers:
            return ("OK", [b""])
        return ("OK", [b" ".join(self.numbers)])

    def fetch(self, message_set, message_parts):
        self.fetch_args.append((message_set, message_parts))
        raw = self.messages.get(message_set)
        if raw is None:
            return ("NO", [None])
        return ("OK", [(b"1 (BODY[] {%d}" % len(raw), raw), b")"])

    def logout(self):
        self.logged_out = True
        return ("BYE", [b"Logging out"])


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.login_args = None
        self.sent = []
        self.send_error = None
        self.login_error = None
        self.closed = False
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.closed = True
        return False

    def login(self, user, password):
        self.login_args = (user, password)
        if self.login_error is not None:
            raise self.login_error
        return ("235", b"ok")

    def send_message(self, message, from_addr=None, to_addrs=None):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(message)
        return {}


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else "not json"

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeGroq:
    """Synchronous stand-in for httpx.Client used by the triage call."""

    def __init__(self, *contents, status_code=200, error=None):
        self.contents = list(contents)
        self.status_code = status_code
        self.error = error
        self.calls: list[dict] = []

    def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers or {}, "json": json})
        if self.error is not None:
            raise self.error
        content = self.contents.pop(0) if self.contents else ""
        return FakeResponse(self.status_code, {"choices": [{"message": {"content": content}}]})


def triage_json(important: bool = True, summary: str = "Ali asked if you are free for dinner tonight.") -> str:
    return json.dumps({"important": important, "summary": summary})


def make_account(name: str = "Work", **overrides) -> EmailAccount:
    data = dict(
        name=name,
        imap_host=f"imap.{name.lower()}.example",
        imap_port=993,
        smtp_host=f"smtp.{name.lower()}.example",
        smtp_port=465,
        user=f"{name.lower()}@example.com",
        password="app-password",
    )
    data.update(overrides)
    return EmailAccount(**data)


def email_raw(
    sender="Ali Khan <ali@example.com>",
    subject="Dinner tonight?",
    date="Tue, 29 Dec 2026 18:00:00 +0500",
    body="Are you free for dinner at eight tonight?",
    message_id="<abc123@example.com>",
    html: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@example.com"
    if subject is not None:
        msg["Subject"] = subject
    if date is not None:
        msg["Date"] = date
    if message_id is not None:
        msg["Message-ID"] = message_id
    if html is not None:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(body)
    return msg.as_bytes()


def inbox(account: EmailAccount, *raw_messages, numbers=None, login_error=None) -> None:
    FakeIMAP.inboxes[account.imap_host] = {
        "messages": {str(i + 1).encode(): raw for i, raw in enumerate(raw_messages)},
        "numbers": numbers,
        "login_error": login_error,
    }


def sample_item(**overrides) -> FetchedEmail:
    data = dict(
        mailbox="Work",
        sender="Ali Khan <ali@example.com>",
        subject="Dinner tonight?",
        date="Tue, 29 Dec 2026 18:00:00 +0500",
        message_id="<abc123@example.com>",
        body="Are you free for dinner at eight tonight?",
    )
    data.update(overrides)
    return FetchedEmail(**data)


# --------------------------------------------------------------------------- configuration
def test_parse_email_accounts_reads_env_and_defaults_ports(monkeypatch):
    raw = json.dumps([
        {"name": "Work", "imap_host": "imap.work.example", "smtp_host": "smtp.work.example",
         "user": "me@work.example", "pass": "work-secret"},
        {"name": "Personal", "imap_host": "imap.mail.example", "imap_port": 1993,
         "smtp_port": 1465, "user": "me@mail.example", "pass": "personal-secret"},
    ])
    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", raw)
    accounts = parse_email_accounts()
    assert [a.name for a in accounts] == ["Work", "Personal"]
    work, personal = accounts
    assert (work.imap_host, work.imap_port, work.smtp_host, work.smtp_port) == (
        "imap.work.example", 993, "smtp.work.example", 465
    )
    assert (work.user, work.password) == ("me@work.example", "work-secret")
    # smtp_host omitted falls back to imap_host; explicit ports are honoured.
    assert (personal.imap_host, personal.imap_port) == ("imap.mail.example", 1993)
    assert (personal.smtp_host, personal.smtp_port) == ("imap.mail.example", 1465)
    # Secrets never appear in repr.
    assert "work-secret" not in repr(work) and "personal-secret" not in repr(personal)


@pytest.mark.parametrize("raw", ["", "   ", "not json", "42", '"text"', None])
def test_parse_email_accounts_fails_gracefully_when_unset_or_invalid(raw):
    assert parse_email_accounts(raw) == []


def test_parse_email_accounts_skips_bad_entries_but_keeps_good_ones():
    raw = json.dumps([
        "not an object",
        {"name": "NoHost", "user": "a@b.c", "pass": "x"},
        {"name": "NoPass", "imap_host": "imap.example", "user": "a@b.c"},
        {"name": "BadPort", "imap_host": "imap.example", "user": "a@b.c", "pass": "x", "imap_port": "abc"},
        {"name": "ZeroPort", "imap_host": "imap.example", "user": "a@b.c", "pass": "x", "smtp_port": 0},
        {"name": "Good", "imap_host": "imap.example", "user": "a@b.c", "pass": "secret"},
        {"name": "good", "imap_host": "imap2.example", "user": "d@e.f", "pass": "secret"},
    ])
    accounts = parse_email_accounts(raw)
    assert [a.name for a in accounts] == ["Good"]
    assert accounts[0].imap_port == 993 and accounts[0].smtp_port == 465
    # A single object is tolerated as a one-item list.
    single = parse_email_accounts(json.dumps(
        {"name": "Solo", "imap_host": "imap.example", "user": "a@b.c", "pass": "secret"}
    ))
    assert [a.name for a in single] == ["Solo"]


def test_find_account_matches_name_case_insensitively_or_by_login():
    work = make_account("Work")
    personal = make_account("Personal", user="me@personal.example")
    accounts = [work, personal]
    assert find_account("work", accounts) is work
    assert find_account(" PERSONAL ", accounts) is personal
    assert find_account("me@personal.example", accounts) is personal
    assert find_account("Missing", accounts) is None
    assert find_account("", accounts) is None
    assert find_account(None, accounts) is None


# --------------------------------------------------------------------------- IMAP fetch
def test_fetch_unread_emails_returns_only_last_24_hours_newest_first_with_short_body():
    account = make_account("Work")
    long_body = "Hello Ghilman, " + ("this is a long paragraph. " * 40)
    old_raw = email_raw(
        sender="Old Sender <old@example.com>", subject="Ancient news",
        date="Sun, 27 Dec 2026 10:00:00 +0500", message_id="<old@example.com>",
    )
    recent_raw = email_raw(
        sender="Ali Khan <ali@example.com>", subject="Dinner tonight?",
        date="Tue, 29 Dec 2026 18:00:00 +0500", body=long_body, message_id="<recent@example.com>",
    )
    no_id_raw = email_raw(
        sender="Sara <sara@example.com>", subject="No message id",
        date="Tue, 29 Dec 2026 17:00:00 +0500", message_id=None, body="Quick note.",
    )
    inbox(account, old_raw, recent_raw, no_id_raw)

    import app.email_watcher as module

    module.imaplib.IMAP4_SSL = FakeIMAP
    try:
        found = email_watcher.fetch_unread_emails(account, now=NOW)
    finally:
        module.imaplib.IMAP4_SSL = imaplib.IMAP4_SSL

    imap = FakeIMAP.instances[0]
    assert (imap.host, imap.port, imap.timeout) == ("imap.work.example", 993, email_watcher.MAIL_TIMEOUT_SECONDS)
    assert imap.login_args == ("work@example.com", "app-password")
    assert imap.selected == ("INBOX", True)  # read-only: checking mail never marks it read
    assert imap.search_args == (None, "UNSEEN", "SINCE", "27-Dec-2026")
    assert all(parts == "(BODY.PEEK[])" for _, parts in imap.fetch_args)  # peek again does not mark seen
    assert imap.logged_out is True

    # Newest first (sequence numbers reversed); the 2-day-old message is excluded by its Date header.
    assert [item.subject for item in found] == ["No message id", "Dinner tonight?"]
    newest, recent = found
    assert newest.message_id.startswith("<synthetic-") and newest.message_id.endswith("@jarvis.local>")
    assert newest.sender == "Sara <sara@example.com>" and newest.body == "Quick note."
    assert recent.mailbox == "Work"
    assert recent.sender == "Ali Khan <ali@example.com>"
    assert recent.subject == "Dinner tonight?"
    assert recent.date == "Tue, 29 Dec 2026 18:00:00 +0500"
    assert recent.message_id == "<recent@example.com>"
    assert recent.body.startswith("Hello Ghilman, this is a long paragraph.")
    assert len(recent.body) <= email_watcher.MAX_BODY_CHARS == 400
    assert recent.body.endswith("...")


def test_fetch_unread_emails_extracts_plain_text_from_multipart_and_html():
    account = make_account("Work")
    multipart = EmailMessage()
    multipart["From"] = "Ali <ali@example.com>"
    multipart["Subject"] = "Multipart"
    multipart["Date"] = "Tue, 29 Dec 2026 18:00:00 +0500"
    multipart["Message-ID"] = "<multi@example.com>"
    multipart.set_content("Plain text part wins.")
    multipart.add_alternative("<p>HTML part should be ignored.</p>", subtype="html")
    multipart.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="invoice.pdf")

    html_only = EmailMessage()
    html_only["From"] = "Bank <bank@example.com>"
    html_only["Subject"] = "HTML only"
    html_only["Date"] = "Tue, 29 Dec 2026 18:30:00 +0500"
    html_only["Message-ID"] = "<html@example.com>"
    html_only.set_content("<html><head><style>p{color:red}</style></head><body><p>Your statement &amp; bill is ready.</p></body></html>", subtype="html")

    empty = EmailMessage()
    empty["From"] = "Nobody <nobody@example.com>"
    empty["Subject"] = "Nothing"
    empty["Date"] = "Tue, 29 Dec 2026 18:45:00 +0500"
    empty["Message-ID"] = "<empty@example.com>"
    empty.set_content("")

    inbox(account, multipart.as_bytes(), html_only.as_bytes(), empty.as_bytes())
    import app.email_watcher as module

    module.imaplib.IMAP4_SSL = FakeIMAP
    try:
        found = email_watcher.fetch_unread_emails(account, now=NOW)
    finally:
        module.imaplib.IMAP4_SSL = imaplib.IMAP4_SSL
    by_id = {item.message_id: item for item in found}
    assert by_id["<multi@example.com>"].body == "Plain text part wins."
    assert by_id["<html@example.com>"].body == "Your statement & bill is ready."
    assert by_id["<empty@example.com>"].body == ""
    assert "invoice.pdf" not in by_id["<multi@example.com>"].body


def test_fetch_unread_emails_handles_empty_mailbox_and_failures_without_raising():
    account = make_account("Work")
    inbox(account, login_error=imaplib.IMAP4.error("authentication failed"))
    import app.email_watcher as module

    module.imaplib.IMAP4_SSL = FakeIMAP
    try:
        assert email_watcher.fetch_unread_emails(account, now=NOW) == []
        assert FakeIMAP.instances[0].logged_out is True
        emails, error = email_watcher._fetch_account(account, now=NOW)
        assert emails == [] and "authentication failed" in error

        # Empty mailbox: search returns no numbers; no fetch calls are made.
        empty_account = make_account("Personal")
        inbox(empty_account)
        assert email_watcher.fetch_unread_emails(empty_account, now=NOW) == []
        assert FakeIMAP.instances[-1].fetch_args == []

        # Constructor failure (DNS/TLS/socket) is swallowed too.
        class BrokenIMAP:
            def __init__(self, *args, **kwargs):
                raise OSError("name or service not known")

        module.imaplib.IMAP4_SSL = BrokenIMAP
        emails, error = email_watcher._fetch_account(account, now=NOW)
        assert emails == [] and "OSError" in error
    finally:
        module.imaplib.IMAP4_SSL = imaplib.IMAP4_SSL


# --------------------------------------------------------------------------- triage
def test_triage_email_sends_email_context_to_groq_and_parses_answer():
    item = sample_item()
    client = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    result = triage_email(item, client=client)
    assert result == {"important": True, "summary": "Ali asked if you are free for dinner tonight.", "ok": True}

    call = client.calls[0]
    assert call["url"] == email_watcher.GROQ_CHAT_URL == "https://api.groq.com/openai/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer gsk_test"
    payload = call["json"]
    assert payload["model"] == "openai/gpt-oss-20b"
    assert payload["temperature"] == 0.0
    system, user = payload["messages"]
    assert system["role"] == "system"
    assert "JSON" in system["content"] and "promotions" in system["content"]
    assert user["role"] == "user"
    for part in ("Mailbox: Work", "From: Ali Khan <ali@example.com>", "Subject: Dinner tonight?",
                 "Are you free for dinner at eight tonight?"):
        assert part in user["content"]


def test_triage_email_prefers_separate_email_credentials_and_falls_back_to_main_groq(monkeypatch):
    item = sample_item()

    # Separate email key and model are used for triage when both are set.
    monkeypatch.setenv("GROQ_EMAIL_API_KEY", "gsk_email")
    monkeypatch.setenv("GROQ_EMAIL_MODEL", "openai/gpt-oss-120b")
    client = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    assert triage_email(item, client=client)["ok"] is True
    assert client.calls[0]["headers"]["Authorization"] == "Bearer gsk_email"
    assert client.calls[0]["json"]["model"] == "openai/gpt-oss-120b"

    # Each setting falls back independently to the main Groq key/model.
    monkeypatch.delenv("GROQ_EMAIL_MODEL")
    monkeypatch.setenv("GROQ_CHAT_MODEL", "openai/gpt-oss-120b")
    key_only = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    assert triage_email(item, client=key_only)["ok"] is True
    assert key_only.calls[0]["headers"]["Authorization"] == "Bearer gsk_email"
    assert key_only.calls[0]["json"]["model"] == "openai/gpt-oss-120b"

    monkeypatch.delenv("GROQ_EMAIL_API_KEY")
    monkeypatch.setenv("GROQ_CHAT_MODEL", "openai/gpt-oss-120b")
    model_only = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    assert triage_email(item, client=model_only)["ok"] is True
    assert model_only.calls[0]["headers"]["Authorization"] == "Bearer gsk_test"
    assert model_only.calls[0]["json"]["model"] == "openai/gpt-oss-120b"

    # With neither email variable set, triage uses the main Groq settings.
    monkeypatch.setenv("GROQ_CHAT_MODEL", "openai/gpt-oss-20b")
    fallback = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    assert triage_email(item, client=fallback)["ok"] is True
    assert fallback.calls[0]["headers"]["Authorization"] == "Bearer gsk_test"
    assert fallback.calls[0]["json"]["model"] == "openai/gpt-oss-20b"

    # Explicit api_key/model arguments still win over both environment settings.
    monkeypatch.setenv("GROQ_EMAIL_API_KEY", "gsk_email")
    monkeypatch.setenv("GROQ_EMAIL_MODEL", "openai/gpt-oss-120b")
    explicit = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."), triage_json(True, "Short."))
    assert triage_email(item, client=explicit, api_key="gsk_explicit", model="openai/explicit-model")["ok"] is True
    assert explicit.calls[0]["headers"]["Authorization"] == "Bearer gsk_explicit"
    assert explicit.calls[0]["json"]["model"] == "openai/explicit-model"

    # triage_and_record passes those explicit credentials through too.
    recorded = triage_and_record(item, client=explicit, api_key="gsk_explicit", model="openai/explicit-model")
    assert recorded["important"] is True and recorded["fresh"] is True and recorded["failed"] is False
    assert explicit.calls[1]["headers"]["Authorization"] == "Bearer gsk_explicit"
    assert explicit.calls[1]["json"]["model"] == "openai/explicit-model"


def test_triage_email_parses_noisy_output_and_string_booleans():
    item = sample_item()
    noisy = 'Here you go: {"important": "yes", "summary": "**Ali** wants to book dinner at eight tonight. https://x.test/a"}'
    assert parse_triage(noisy, item) == {"important": True, "summary": "Ali wants to book dinner at eight tonight."}
    assert parse_triage('{"important": false, "summary": "Big sale"}', item) == {
        "important": False, "summary": "Big sale"
    }
    assert parse_triage("not json at all", item) == {"important": False, "summary": ""}
    assert parse_triage('{"important": "no", "summary": "Newsletter"}', sample_item())["important"] is False
    assert parse_triage("", item) == {"important": False, "summary": ""}
    assert parse_triage('{"important": true, "summary": ""}', item) == {
        "important": True, "summary": "Ali Khan <ali@example.com> emailed about Dinner tonight?."
    }


def test_triage_email_falls_back_on_errors_missing_key_and_missing_summary():
    item = sample_item()
    # Important but no summary: a plain sentence is built from the sender and subject.
    result = triage_email(item, client=FakeGroq('{"important": true, "summary": ""}'))
    assert result["important"] is True and "Ali Khan" in result["summary"] and "Dinner tonight?" in result["summary"]
    # HTTP errors and network exceptions never raise; ok=False marks them as failures to retry.
    failed = {"important": False, "summary": "", "ok": False}
    assert triage_email(item, client=FakeGroq("x", status_code=500)) == failed
    assert triage_email(item, client=FakeGroq("x", status_code=429)) == failed
    assert triage_email(item, client=FakeGroq(error=RuntimeError("groq down"))) == failed
    # Unreadable JSON body.
    class BadJson:
        def post(self, url, headers=None, json=None):
            raise ValueError("bad body")

    assert triage_email(item, client=BadJson()) == failed
    # A 200 response without usable message content (for example a tool-call reply) is a failure too.
    class NoContent:
        def post(self, url, headers=None, json=None):
            return FakeResponse(200, {"choices": [{"message": {"content": None}}]})

    assert triage_email(item, client=NoContent()) == failed
    # No API key: no request is made at all.
    no_key_client = FakeGroq(triage_json(True))
    assert triage_email(item, client=no_key_client, api_key="") == failed
    assert no_key_client.calls == []


def test_triage_and_record_stores_result_and_reuses_it_without_asking_groq_again():
    item = sample_item()
    first = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    result = triage_and_record(item, client=first)
    assert result == {
        "message_id": "<abc123@example.com>", "mailbox": "Work", "sender": "Ali Khan <ali@example.com>",
        "subject": "Dinner tonight?", "date": "Tue, 29 Dec 2026 18:00:00 +0500",
        "important": True, "summary": "Ali asked if you are free for dinner tonight.",
        "fresh": True, "failed": False,
    }
    assert len(first.calls) == 1
    stored = memory.get_seen_email("<abc123@example.com>")
    assert stored["important"] is True and stored["mailbox"] == "Work"
    assert stored["summary"] == "Ali asked if you are free for dinner tonight."
    assert memory.is_email_seen("<abc123@example.com>") is True
    assert memory.is_email_seen("<never-seen@example.com>") is False

    # A second pass returns the stored triage and never calls Groq again.
    second = FakeGroq(triage_json(False, "Different answer"))
    again = triage_and_record(item, client=second)
    assert again["important"] is True and again["summary"] == "Ali asked if you are free for dinner tonight."
    assert again["fresh"] is False and again["failed"] is False
    assert second.calls == []


# --------------------------------------------------------------------------- check_emails
def test_check_emails_text_uses_separate_email_credentials_from_env(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    monkeypatch.setenv("GROQ_EMAIL_API_KEY", "gsk_email")
    monkeypatch.setenv("GROQ_EMAIL_MODEL", "openai/gpt-oss-120b")
    client = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))

    # check_emails has no Settings object, so it reads the separate email variables itself.
    text = check_emails_text("Work", accounts=[work], now=NOW, client=client)
    assert text.startswith("1 important unread email in the Work mailbox: 1. From Ali Khan")
    assert client.calls[0]["headers"]["Authorization"] == "Bearer gsk_email"
    assert client.calls[0]["json"]["model"] == "openai/gpt-oss-120b"

    # Once stored, the same email is answered without calling Groq again.
    assert check_emails_text("Work", accounts=[work], now=NOW, client=FakeGroq()) == text


def test_check_emails_text_reports_important_messages_and_ignores_noise():
    work = make_account("Work")
    personal = make_account("Personal")
    inbox(
        work,
        email_raw(sender="Ali Khan <ali@example.com>", subject="Dinner tonight?", message_id="<w1@example.com>",
                  body="Are you free for dinner at eight?"),
    )
    inbox(
        personal,
        email_raw(sender="Mega Sale <promo@shop.example>", subject="50% off everything", message_id="<p1@example.com>",
                  body="Huge discounts today only."),
        email_raw(sender="Bank <alerts@bank.example>", subject="Card payment due", message_id="<p2@example.com>",
                  body="Your card payment of 5000 rupees is due on Friday."),
    )
    # Work is checked first, then Personal newest-first (the bank alert was received after the promo).
    client = FakeGroq(
        triage_json(True, "Ali asked if you are free for dinner at eight."),
        triage_json(True, "The bank says your card payment is due on Friday."),
        triage_json(False, "A shop is advertising a sale."),
    )
    import app.email_watcher as module

    module.imaplib.IMAP4_SSL = FakeIMAP
    try:
        text = check_emails_text(None, accounts=[work, personal], now=NOW, client=client)
    finally:
        module.imaplib.IMAP4_SSL = imaplib.IMAP4_SSL
    assert text.startswith("2 important unread emails in your mailboxes: 1. ")
    assert "From Ali Khan <ali@example.com> (Work): Ali asked if you are free for dinner at eight |" in text
    assert "2. From Bank <alerts@bank.example> (Personal): The bank says your card payment is due on Friday." in text
    assert text.endswith("on Friday.") and ".." not in text
    assert "Mega Sale" not in text and "50% off" not in text
    assert len(client.calls) == 3
    # The promo was recorded as seen (not important) so it is never triaged or announced again.
    assert memory.get_seen_email("<p1@example.com>")["important"] is False
    assert memory.get_seen_email("<w1@example.com>")["important"] is True


def test_check_emails_text_single_mailbox_reuses_stored_triage_and_handles_none_important():
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    import app.email_watcher as module

    module.imaplib.IMAP4_SSL = FakeIMAP
    try:
        first = check_emails_text("work", accounts=[work], now=NOW, client=groq)
        assert first.startswith("1 important unread email in the Work mailbox: ")
        assert "From Ali Khan <ali@example.com>: Ali asked if you are free for dinner tonight." in first
        assert len(groq.calls) == 1
        # Second check reuses the stored triage: no new Groq request, same answer.
        never = FakeGroq()
        assert check_emails_text("Work", accounts=[work], now=NOW, client=never) == first
        assert never.calls == []

        # A mailbox with only noise says so plainly.
        quiet = make_account("Quiet")
        inbox(quiet, email_raw(sender="Newsletter <news@example.com>", subject="Weekly digest", message_id="<q1@example.com>"))
        noise_client = FakeGroq(triage_json(False, "A newsletter."))
        text = check_emails_text("Quiet", accounts=[quiet], now=NOW, client=noise_client)
        assert text == "No important unread emails in the Quiet mailbox in the last 24 hours, sir."
    finally:
        module.imaplib.IMAP4_SSL = imaplib.IMAP4_SSL


def test_check_emails_text_reports_unconfigured_unknown_and_unreachable_mailboxes():
    work = make_account("Work")
    personal = make_account("Personal")
    assert "EMAIL_ACCOUNTS_JSON" in check_emails_text(None, accounts=[], now=NOW)
    unknown = check_emails_text("Missing", accounts=[work, personal], now=NOW)
    assert unknown == "No mailbox named Missing is configured. Configured mailboxes: Work, Personal."

    inbox(work, login_error=imaplib.IMAP4.error("authentication failed"))
    inbox(personal, email_raw(message_id="<p1@example.com>"))
    client = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    import app.email_watcher as module

    module.imaplib.IMAP4_SSL = FakeIMAP
    try:
        # All mailboxes requested: the broken one is reported while the good one still answers.
        text = check_emails_text(None, accounts=[work, personal], now=NOW, client=client)
        assert "1 important unread email in your mailboxes" in text
        assert "could not check the Work mailbox right now" in text
        # Only the broken mailbox: an explicit "couldn't check" rather than "no important emails".
        broken = check_emails_text("Work", accounts=[work], now=NOW, client=FakeGroq())
        assert broken.startswith("I couldn't check Work right now")
    finally:
        module.imaplib.IMAP4_SSL = imaplib.IMAP4_SSL


# --------------------------------------------------------------------------- send_email
def test_send_email_text_sends_new_email_via_smtp_ssl():
    work = make_account("Work")
    import app.email_watcher as module

    module.smtplib.SMTP_SSL = FakeSMTP
    try:
        text = send_email_text("Work", "ali@example.com", "Running late", "I will be there by nine.", accounts=[work])
    finally:
        module.smtplib.SMTP_SSL = smtplib.SMTP_SSL
    assert text == "Sent the email to ali@example.com from the Work mailbox: Running late."
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port, smtp.timeout) == ("smtp.work.example", 465, email_watcher.MAIL_TIMEOUT_SECONDS)
    assert smtp.context is not None and smtp.closed is True
    assert smtp.login_args == ("work@example.com", "app-password")
    sent = smtp.sent[0]
    assert isinstance(sent, EmailMessage)
    assert sent["From"] == "work@example.com"
    assert sent["To"] == "ali@example.com"
    assert sent["Subject"] == "Running late"
    assert sent["Message-ID"] and sent["Date"]
    assert "In-Reply-To" not in sent and "References" not in sent
    assert sent.get_content().strip() == "I will be there by nine."


def test_send_email_text_reply_sets_in_reply_to_and_references():
    work = make_account("Work")
    import app.email_watcher as module

    module.smtplib.SMTP_SSL = FakeSMTP
    try:
        text = send_email_text(
            "Work", "Ali <ali@example.com>", "Re: Dinner tonight?", "Yes, eight works.",
            "<abc123@example.com>", accounts=[work],
        )
        assert text.startswith("Sent the reply to ali@example.com from the Work mailbox: Re: Dinner tonight?")
        sent = FakeSMTP.instances[0].sent[0]
        assert sent["In-Reply-To"] == "<abc123@example.com>"
        assert sent["References"] == "<abc123@example.com>"
        assert sent["To"] == "ali@example.com"

        # A bare Message-ID without angle brackets is wrapped.
        send_email_text("Work", "ali@example.com", "Re: Hi", "Body", "abc123@example.com", accounts=[work])
        sent2 = FakeSMTP.instances[1].sent[0]
        assert sent2["In-Reply-To"] == "<abc123@example.com>"
        assert sent2["References"] == "<abc123@example.com>"

        # Header-like junk in the reply id is ignored: the mail goes out as a plain new email.
        junk = send_email_text(
            "Work", "ali@example.com", "Hi", "Body", "abc123@example.com\r\nBcc: evil@example.com", accounts=[work]
        )
        sent3 = FakeSMTP.instances[2].sent[0]
        assert junk == "Sent the email to ali@example.com from the Work mailbox: Hi."
        assert sent3["In-Reply-To"] is None and sent3["References"] is None and sent3["Bcc"] is None
    finally:
        module.smtplib.SMTP_SSL = smtplib.SMTP_SSL


def test_send_email_text_validates_inputs_and_picks_or_asks_for_a_mailbox():
    work = make_account("Work")
    personal = make_account("Personal")
    accounts = [work, personal]
    assert "EMAIL_ACCOUNTS_JSON" in send_email_text("Work", "ali@example.com", "Hi", "Body", accounts=[])
    unknown = send_email_text("Missing", "ali@example.com", "Hi", "Body", accounts=accounts)
    assert unknown == "No mailbox named Missing is configured. Configured mailboxes: Work, Personal."
    # Blank mailbox with several accounts asks which one; with one account it is used.
    ask = send_email_text("", "ali@example.com", "Hi", "Body", accounts=accounts)
    assert ask == "Tell me which mailbox to send from: Work, Personal."

    import app.email_watcher as module

    module.smtplib.SMTP_SSL = FakeSMTP
    try:
        for bad in ("not-an-address", "a@b", "ali@example.com, evil@example.com", "ali@example.com\r\nBcc: x@y.z", ""):
            text = send_email_text("Work", bad, "Hi", "Body", accounts=accounts)
            assert "doesn't look valid" in text, bad
        assert "body is empty" in send_email_text("Work", "ali@example.com", "Hi", "   ", accounts=accounts)
        assert FakeSMTP.instances == []  # nothing reached SMTP
        single = send_email_text("", "ali@example.com", "", "Body text", accounts=[work])
        assert single == "Sent the email to ali@example.com from the Work mailbox: (no subject)."
        assert FakeSMTP.instances[0].login_args == ("work@example.com", "app-password")
    finally:
        module.smtplib.SMTP_SSL = smtplib.SMTP_SSL


def test_send_email_text_reports_smtp_failures_without_raising():
    work = make_account("Work")
    import app.email_watcher as module

    def broken_send(self, message, from_addr=None, to_addrs=None):
        raise smtplib.SMTPException("550 mailbox unavailable")

    original_send = FakeSMTP.send_message
    module.smtplib.SMTP_SSL = FakeSMTP
    FakeSMTP.send_message = broken_send
    try:
        text = send_email_text("Work", "ali@example.com", "Hi", "Body", accounts=[work])
        assert text == "I couldn't send that email right now (SMTPException); the mail server did not accept it."
        assert "550 mailbox unavailable" not in text  # server details stay in the log, never in speech
        assert "app-password" not in text

        # A refused login is reported just as calmly.
        def broken_login(self, user, password):
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

        original_login = FakeSMTP.login
        FakeSMTP.login = broken_login
        try:
            refused = send_email_text("Work", "ali@example.com", "Hi", "Body", accounts=[work])
        finally:
            FakeSMTP.login = original_login
        assert "couldn't send that email right now (SMTPAuthenticationError)" in refused
    finally:
        FakeSMTP.send_message = original_send
        module.smtplib.SMTP_SSL = smtplib.SMTP_SSL


# --------------------------------------------------------------------------- watcher
class FakeSip:
    def __init__(self, *, registered: bool = True, call_active: bool = False) -> None:
        self.registered = registered
        self.call_active = call_active
        self.calls: list[dict] = []
        self.error: Exception | None = None

    def place_call(self, uri: str, message: str = "", *, reminder: str = "", email_context: dict | None = None) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append({"uri": uri, "message": message, "reminder": reminder, "email_context": email_context})


class FakeOpenerBrain:
    def __init__(
        self,
        opener: str = "Hey Ghilmaan, Ali just emailed your Work inbox about dinner tonight.",
        error: Exception | None = None,
    ) -> None:
        self.opener = opener
        self.error = error
        self.calls: list[dict] = []

    async def compose_email_opener(self, summary: str, *, mailbox: str = "", sender: str = "", subject: str = "", now=None) -> str:
        self.calls.append({"summary": summary, "mailbox": mailbox, "sender": sender, "subject": subject})
        if self.error is not None:
            raise self.error
        return self.opener


def make_watcher(
    *, accounts=None, sip=None, brain=None, triage_client=None, clock=None,
    interval: float = EMAIL_POLL_SECONDS, cooldown: float = EMAIL_COOLDOWN_SECONDS,
    baselined: bool = True, state_path=None, **settings_overrides,
):
    settings = make_settings(**settings_overrides)
    sip = sip if sip is not None else FakeSip()
    brain = brain if brain is not None else FakeOpenerBrain()
    clock = clock if clock is not None else {"now": NOW}
    account_list = [make_account("Work")] if accounts is None else list(accounts)
    # Tests always point the watcher at an isolated state file (never the repo's ./data).
    resolved_state = (
        Path(state_path)
        if state_path is not None
        else Path(os.environ.get("EMAIL_STATE_PATH") or (Path(settings.data_dir) / "email_watcher_state.json"))
    )
    state_path = resolved_state
    if baselined:
        # Most tests exercise a long-running watcher: its mailboxes are already baselined in the
        # state file, so the first tick triages new mail instead of recording a startup baseline.
        # Pass baselined=False to test the real first-start baseline behaviour.
        target = resolved_state
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({
                "version": 1,
                "mailboxes": {
                    account.name: {"seen": [], "baseline_at": NOW.isoformat(), "last_alerted_at": None}
                    for account in account_list
                },
            }),
            encoding="utf-8",
        )
    watcher = EmailWatcher(
        settings=settings,
        sip=sip,
        brain=brain,
        accounts=account_list,
        interval=interval,
        cooldown=cooldown,
        now=lambda: clock["now"],
        triage_client=triage_client,
        state_path=state_path,
    )
    return watcher, sip, brain, clock


def _use_fake_imap(monkeypatch):
    monkeypatch.setattr(email_watcher.imaplib, "IMAP4_SSL", FakeIMAP)


async def test_tick_announces_important_email_with_llm_opener_and_pins_context(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher, sip, brain, _ = make_watcher(accounts=[work], triage_client=groq)

    announced = await watcher.tick()
    assert isinstance(announced, FetchedEmail) and announced.message_id == "<w1@example.com>"
    expected_summary = "Ali asked if you are free for dinner tonight."
    opener = "Hey Ghilmaan, Ali just emailed your Work inbox about dinner tonight."
    assert brain.calls == [{
        "summary": expected_summary, "mailbox": "Work",
        "sender": "Ali Khan <ali@example.com>", "subject": "Dinner tonight?",
    }]
    assert len(sip.calls) == 1
    call = sip.calls[0]
    assert call["uri"] == "sip:ghilman@sip.linphone.org"
    assert call["message"] == opener
    assert call["reminder"] == ""
    assert call["email_context"] == {
        "message_id": "<w1@example.com>", "mailbox": "Work", "sender": "Ali Khan <ali@example.com>",
        "subject": "Dinner tonight?", "date": "Tue, 29 Dec 2026 18:00:00 +0500",
        "important": True, "summary": expected_summary, "fresh": True, "failed": False,
    }
    stored = memory.get_seen_email("<w1@example.com>")
    assert stored["important"] is True and stored["summary"] == expected_summary
    assert len(groq.calls) == 1

    # The next tick finds the email already seen: no second triage and no second call.
    assert await watcher.tick() is None
    assert len(sip.calls) == 1 and len(brain.calls) == 1 and len(groq.calls) == 1


async def test_tick_triages_with_separate_email_credentials_from_settings(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher, sip, brain, _ = make_watcher(
        accounts=[work],
        triage_client=groq,
        GROQ_EMAIL_API_KEY="gsk_email",
        GROQ_EMAIL_MODEL="openai/gpt-120b",
    )

    assert (await watcher.tick()).message_id == "<w1@example.com>"
    assert len(groq.calls) == 1
    assert groq.calls[0]["headers"]["Authorization"] == "Bearer gsk_email"
    assert groq.calls[0]["json"]["model"] == "openai/gpt-120b"
    assert len(sip.calls) == 1 and len(brain.calls) == 1
    assert memory.get_seen_email("<w1@example.com>")["important"] is True


async def test_tick_records_noise_as_seen_and_never_calls_for_it(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(sender="Mega Sale <promo@shop.example>", subject="50% off", message_id="<p1@example.com>"))
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(False, "A shop is advertising a sale."))
    watcher, sip, brain, _ = make_watcher(accounts=[work], triage_client=groq)

    assert await watcher.tick() is None
    assert sip.calls == [] and brain.calls == []
    assert len(groq.calls) == 1
    assert memory.get_seen_email("<p1@example.com>")["important"] is False
    assert await watcher.tick() is None
    assert len(groq.calls) == 1  # noise is not re-triaged on every poll


async def test_tick_skips_while_call_active_or_unregistered_and_tries_again_later(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    sip = FakeSip(call_active=True)
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher, sip, brain, _ = make_watcher(accounts=[work], sip=sip, triage_client=groq)

    assert await watcher.tick() is None
    assert sip.calls == [] and groq.calls == [] and FakeIMAP.instances == []
    assert memory.is_email_seen("<w1@example.com>") is False  # stays unseen for the next tick

    sip.call_active = False
    sip.registered = False
    assert await watcher.tick() is None
    assert sip.calls == [] and groq.calls == [] and FakeIMAP.instances == []

    sip.registered = True
    assert (await watcher.tick()).message_id == "<w1@example.com>"
    assert len(sip.calls) == 1


async def test_tick_cooldown_prevents_back_to_back_calls(monkeypatch):
    work = make_account("Work")
    inbox(
        work,
        email_raw(sender="Ali <ali@example.com>", subject="First", message_id="<m1@example.com>"),
        email_raw(sender="Bank <bank@example.com>", subject="Second", message_id="<m2@example.com>"),
    )
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(
        triage_json(True, "Ali asked if you are free for dinner tonight."),
        triage_json(True, "The bank says your card payment is due on Friday."),
    )
    clock = {"now": NOW}
    watcher, sip, brain, _ = make_watcher(accounts=[work], triage_client=groq, clock=clock)
    assert EMAIL_COOLDOWN_SECONDS == 600.0 and EMAIL_POLL_SECONDS == 300.0

    # Newest first: the bank email (second in the inbox) is announced first.
    first = await watcher.tick()
    assert first.message_id == "<m2@example.com>" and len(sip.calls) == 1
    imports_after_first = len(FakeIMAP.instances)

    # Within the cooldown nothing is fetched, triaged or dialled — even though another important email waits.
    clock["now"] = NOW + timedelta(minutes=9, seconds=59)
    assert await watcher.tick() is None
    assert len(sip.calls) == 1 and len(FakeIMAP.instances) == imports_after_first
    assert memory.is_email_seen("<m1@example.com>") is False

    # Once 10 minutes have passed the waiting email earns the next call.
    clock["now"] = NOW + timedelta(minutes=10)
    second = await watcher.tick()
    assert second.message_id == "<m1@example.com>" and len(sip.calls) == 2
    assert sip.calls[1]["email_context"]["sender"] == "Ali <ali@example.com>"
    assert memory.get_seen_email("<m1@example.com>")["important"] is True


async def test_tick_falls_back_to_plain_opener_when_brain_fails_or_returns_blank(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    summary = "Ali asked if you are free for dinner tonight."
    expected = email_fallback_opener("Work", "Ali Khan <ali@example.com>", summary)
    assert expected.startswith("Quick heads-up, sir, from your Work mailbox:")

    for index, brain in enumerate((FakeOpenerBrain(error=RuntimeError("groq down")), FakeOpenerBrain(opener="   "), None)):
        work = make_account("Work")
        inbox(work, email_raw(message_id=f"<w{index}@example.com>"))
        watcher, sip, _, _ = make_watcher(
            accounts=[work], brain=brain, triage_client=FakeGroq(triage_json(True, summary))
        )
        if brain is None:
            watcher._brain = None  # no LLM available at all: still calls with the plain line
        assert await watcher.tick() is not None
        assert sip.calls[0]["message"] == expected
        assert "Reminder:" not in sip.calls[0]["message"]


async def test_tick_place_call_failure_marks_seen_and_does_not_retry(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    sip = FakeSip()
    sip.error = RuntimeError("Another call is already in progress.")
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher, sip, brain, _ = make_watcher(accounts=[work], sip=sip, triage_client=groq)

    assert await watcher.tick() is None
    assert sip.calls == []
    # Recorded as handled first, so the failed call can never turn into repeated dialling.
    assert memory.get_seen_email("<w1@example.com>")["important"] is True
    sip.error = None
    assert await watcher.tick() is None
    assert sip.calls == [] and len(groq.calls) == 1


async def test_tick_survives_imap_failures_and_seen_db_failures(monkeypatch):
    work = make_account("Work")
    personal = make_account("Personal")
    inbox(work, login_error=imaplib.IMAP4.error("authentication failed"))
    inbox(personal, email_raw(message_id="<p1@example.com>"))
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher, sip, brain, _ = make_watcher(accounts=[work, personal], triage_client=groq)

    # The first mailbox fails; the second is still checked and announced.
    announced = await watcher.tick()
    assert announced.message_id == "<p1@example.com>" and len(sip.calls) == 1

    # If seen_emails cannot be read, the tick quietly skips instead of announcing blindly.
    work2 = make_account("Work")
    email2_id = "<w2@example.com>"
    inbox(work2, email_raw(message_id=email2_id))
    with sqlite3.connect(memory.default_db_path()) as conn:
        conn.execute("DELETE FROM seen_emails")
    watcher2, sip2, brain2, _ = make_watcher(accounts=[work2], triage_client=FakeGroq(triage_json(True, "Ali wrote.")))
    real_is_seen = memory.is_email_seen

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    memory.is_email_seen = boom
    try:
        assert await watcher2.tick() is None
        assert sip2.calls == [] and brain2.calls == []
    finally:
        memory.is_email_seen = real_is_seen


async def test_tick_triage_failure_does_not_call_and_background_loop_starts_and_stops(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    # Groq unreachable: the failure is never recorded as "not important"; the email stays unseen so
    # the next poll retries it, and nothing is announced or recorded.
    groq = FakeGroq(error=RuntimeError("groq down"))
    watcher, sip, brain, _ = make_watcher(accounts=[work], triage_client=groq)
    assert await watcher.tick() is None
    assert sip.calls == [] and brain.calls == []
    assert memory.get_seen_email("<w1@example.com>") is None
    assert memory.is_email_seen("<w1@example.com>") is False
    assert len(groq.calls) == 1

    # Once Groq recovers, the very next tick triages the same email and announces it.
    groq.error = None
    groq.contents = [triage_json(True, "Ali asked if you are free for dinner tonight.")]
    announced = await watcher.tick()
    assert isinstance(announced, FetchedEmail) and announced.message_id == "<w1@example.com>"
    assert len(sip.calls) == 1 and len(groq.calls) == 2
    assert memory.get_seen_email("<w1@example.com>")["important"] is True
    with sqlite3.connect(memory.default_db_path()) as conn:
        conn.execute("DELETE FROM seen_emails")
    sip.calls.clear()
    brain.calls.clear()

    # Background loop dispatches, is idempotent, and stops cleanly.
    with sqlite3.connect(memory.default_db_path()) as conn:
        conn.execute("DELETE FROM seen_emails")
    inbox(work, email_raw(message_id="<w2@example.com>"))
    loop_watcher, sip, brain, _ = make_watcher(
        accounts=[work], interval=0.05, triage_client=FakeGroq(triage_json(True, "Ali asked about dinner."))
    )
    loop_watcher.start()
    loop_watcher.start()
    assert loop_watcher.running
    assert await wait_until(lambda: len(sip.calls) == 1, 2.0)
    assert sip.calls[0]["email_context"]["summary"] == "Ali asked about dinner."

    await loop_watcher.stop()
    assert not loop_watcher.running
    await loop_watcher.stop()  # stopping twice is harmless

    # Once stopped, a new important email is left alone.
    with sqlite3.connect(memory.default_db_path()) as conn:
        conn.execute("DELETE FROM seen_emails")
    inbox(work, email_raw(message_id="<w3@example.com>"))
    await asyncio.sleep(0.2)
    assert len(sip.calls) == 1
    assert memory.is_email_seen("<w3@example.com>") is False

    # A fresh watcher (new cooldown window, new SIP client) announces it on its first tick.
    second, second_sip, brain, _ = make_watcher(
        accounts=[work], interval=0.05, triage_client=FakeGroq(triage_json(True, "Ali asked about lunch."))
    )
    second.start()
    assert await wait_until(lambda: len(second_sip.calls) == 1, 2.0)
    assert second_sip.calls[0]["email_context"]["message_id"] == "<w3@example.com>"
    assert second_sip.calls[0]["email_context"]["summary"] == "Ali asked about lunch."
    assert len(sip.calls) == 1  # the stopped watcher's client never dialled again
    await second.stop()


async def test_background_loop_survives_a_failing_tick(monkeypatch):
    watcher, sip, brain, _ = make_watcher(accounts=[make_account("Work")], interval=0.05)
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("temporary glitch")
        return None

    monkeypatch.setattr(watcher, "tick", flaky)
    watcher.start()
    assert await wait_until(lambda: calls["n"] >= 2, 2.0)
    assert watcher.running
    await watcher.stop()
    assert not watcher.running


async def test_watcher_without_accounts_does_nothing(monkeypatch):
    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", "")
    watcher, sip, brain, _ = make_watcher(accounts=[])
    assert watcher.accounts == []
    watcher.start()
    await asyncio.sleep(0.05)
    assert not watcher.running  # the loop exits immediately when nothing is configured
    assert await watcher.tick() is None
    assert sip.calls == [] and brain.calls == []
    await watcher.stop()


async def test_watcher_true_cooldown_is_configured_for_ten_minutes_and_uses_settings_target(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    watcher, sip, brain, _ = make_watcher(
        accounts=[work],
        triage_client=FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight.")),
        TARGET_SIP_URI="sip:friend@sip.linphone.org",
    )
    assert await watcher.tick() is not None
    assert sip.calls[0]["uri"] == "sip:friend@sip.linphone.org"
    # A reminder text is never attached to an email call (and vice versa).
    assert sip.calls[0]["reminder"] == ""
    assert sip.calls[0]["email_context"]["mailbox"] == "Work"

# --------------------------------------------------------------------------- startup baseline and persisted seen state
async def test_initial_startup_baseline_records_existing_mail_as_seen_without_calling(monkeypatch):
    work = make_account("Work")
    personal = make_account("Personal")
    inbox(work, email_raw(message_id="<old1@example.com>"), email_raw(message_id="<old2@example.com>"))
    inbox(personal, email_raw(message_id="<p-old@example.com>"))
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    # No state file yet: the first poll is the startup baseline.
    watcher, sip, brain, clock = make_watcher(accounts=[work, personal], triage_client=groq, baselined=False)

    assert await watcher.tick() is None
    assert sip.calls == [] and brain.calls == []
    assert groq.calls == []  # existing mail is never triaged during the baseline
    for message_id in ("<old1@example.com>", "<old2@example.com>", "<p-old@example.com>"):
        assert memory.is_email_seen(message_id) is True
        assert memory.get_seen_email(message_id)["important"] is False
    state = json.loads(Path(watcher.state_path).read_text(encoding="utf-8"))
    assert set(state["mailboxes"]["Work"]["seen"]) == {"<old1@example.com>", "<old2@example.com>"}
    assert state["mailboxes"]["Personal"]["seen"] == ["<p-old@example.com>"]
    assert state["mailboxes"]["Work"]["baseline_at"] and state["mailboxes"]["Personal"]["baseline_at"]
    assert state["mailboxes"]["Work"]["last_alerted_at"] is None

    # Mail that arrives after startup is still triaged and announced on the very next poll.
    inbox(
        work,
        email_raw(message_id="<old1@example.com>"),
        email_raw(message_id="<old2@example.com>"),
        email_raw(message_id="<new@example.com>"),
    )
    announced = await watcher.tick()
    assert isinstance(announced, FetchedEmail) and announced.message_id == "<new@example.com>"
    assert len(sip.calls) == 1 and len(groq.calls) == 1 and len(brain.calls) == 1
    state = json.loads(Path(watcher.state_path).read_text(encoding="utf-8"))
    assert "<new@example.com>" in state["mailboxes"]["Work"]["seen"]
    assert state["mailboxes"]["Work"]["last_alerted_at"]


async def test_seen_state_json_suppresses_old_mail_after_restart_even_without_memory_db(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    first, sip, brain, _ = make_watcher(accounts=[work], triage_client=groq)

    assert (await first.tick()).message_id == "<w1@example.com>"
    assert len(sip.calls) == 1 and len(groq.calls) == 1
    state_file = Path(first.state_path)
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert "<w1@example.com>" in state["mailboxes"]["Work"]["seen"]
    assert state["mailboxes"]["Work"]["last_alerted_at"]

    # Simulate a container restart/redeploy: brand-new watcher and process, the memory database is
    # gone (or was never on a persistent volume), but the JSON state file survived.
    Path(memory.default_db_path()).unlink()
    restarted, sip2, brain2, _ = make_watcher(
        accounts=[work], triage_client=FakeGroq(triage_json(True, "Ali wrote again.")), baselined=False
    )
    assert restarted.state_path == state_file
    assert await restarted.tick() is None
    assert sip2.calls == [] and brain2.calls == []
    # The persisted ID is enough on its own: the email is not even re-triaged.
    hot = FakeGroq(triage_json(True, "Ali wrote again."))
    restarted2, sip3, brain3, _ = make_watcher(accounts=[work], triage_client=hot, baselined=False)
    assert await restarted2.tick() is None
    assert hot.calls == [] and sip3.calls == []
    assert not Path(memory.default_db_path()).exists() or memory.is_email_seen("<w1@example.com>")

    # New mail after the restart still gets triaged and announced.
    inbox(work, email_raw(message_id="<w1@example.com>"), email_raw(message_id="<w2@example.com>"))
    announced = await restarted.tick()
    assert announced.message_id == "<w2@example.com>"
    assert len(sip2.calls) == 1 and len(hot.calls) == 0 and len(restarted._triage_client.calls) == 1


async def test_missing_or_corrupt_state_file_falls_back_to_startup_baseline(tmp_path, monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"))
    _use_fake_imap(monkeypatch)
    state_file = tmp_path / "email_state.json"

    # Missing file: baseline on the first tick, no Groq, no call.
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher, sip, brain, _ = make_watcher(
        accounts=[work], triage_client=groq, baselined=False, state_path=state_file
    )
    assert await watcher.tick() is None
    assert sip.calls == [] and groq.calls == [] and memory.is_email_seen("<w1@example.com>")
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["mailboxes"]["Work"]["seen"] == ["<w1@example.com>"]

    # Corrupt file: treated like no state at all, so old mail is baselined again and never alerts.
    Path(memory.default_db_path()).unlink()
    state_file.write_text("{not valid json", encoding="utf-8")
    groq2 = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher2, sip2, brain2, _ = make_watcher(
        accounts=[work], triage_client=groq2, baselined=False, state_path=state_file
    )
    assert await watcher2.tick() is None
    assert sip2.calls == [] and groq2.calls == []
    repaired = json.loads(state_file.read_text(encoding="utf-8"))
    assert repaired["mailboxes"]["Work"]["baseline_at"]
    assert repaired["mailboxes"]["Work"]["seen"] == ["<w1@example.com>"]


async def test_failed_baseline_fetch_is_retried_and_never_alerts_before_it_succeeds(monkeypatch):
    work = make_account("Work")
    inbox(work, email_raw(message_id="<w1@example.com>"), login_error=imaplib.IMAP4.error("authentication failed"))
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(True, "Ali asked if you are free for dinner tonight."))
    watcher, sip, brain, _ = make_watcher(accounts=[work], triage_client=groq, baselined=False)

    # IMAP down at startup: nothing is baselined, nothing is called, and the mailbox is not triaged.
    assert await watcher.tick() is None
    assert sip.calls == [] and groq.calls == [] and brain.calls == []
    state_file = Path(watcher.state_path)
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"mailboxes": {}}
    assert not state["mailboxes"].get("Work", {}).get("baseline_at")

    # Once IMAP recovers, the next tick records the old mail as seen without calling.
    inbox(work, email_raw(message_id="<w1@example.com>"))
    assert await watcher.tick() is None
    assert sip.calls == [] and groq.calls == [] and memory.is_email_seen("<w1@example.com>")
    state = json.loads(Path(watcher.state_path).read_text(encoding="utf-8"))
    assert state["mailboxes"]["Work"]["baseline_at"]

    # Only mail arriving after the baseline is announced.
    inbox(work, email_raw(message_id="<w1@example.com>"), email_raw(message_id="<w2@example.com>"))
    announced = await watcher.tick()
    assert announced.message_id == "<w2@example.com>" and len(sip.calls) == 1 and len(groq.calls) == 1


# --------------------------------------------------------------------------- Google account data-sharing notices
def test_google_account_data_sharing_notice_phrases_are_detected_for_the_google_sender():
    for subject, body in (
        ("You shared some Google Account data with Reave", "You shared some Google Account data with Reave."),
        ("Data sharing update", "You shared your account data with Reave on 29 December."),
        ("Sharing update", "You shared account data with an app called Reave."),
    ):
        notice = sample_item(sender="Google <noreply-accounts@google.com>", subject=subject, body=body)
        assert is_google_data_sharing_notice(notice) is True
    # Same wording from another sender, or the Google sender without the sharing wording, is not filtered.
    assert is_google_data_sharing_notice(
        sample_item(sender="Ali <ali@example.com>", subject="You shared some Google Account data with me")
    ) is False
    assert is_google_data_sharing_notice(
        sample_item(sender="Google <noreply-accounts@google.com>", subject="Welcome to Google", body="Hello there.")
    ) is False


def test_google_account_data_sharing_notices_are_ignored_without_asking_groq():
    notice = sample_item(
        sender="Google <noreply-accounts@google.com>",
        subject="You shared some Google Account data with Reave",
        body="You shared some Google Account data with Reave. You can review this in your Google Account.",
        message_id="<share@example.com>",
    )
    groq = FakeGroq(triage_json(True, "Google shared account data with Reave."))
    result = triage_and_record(notice, client=groq)
    assert result["important"] is False and result["summary"] == "" and result["failed"] is False
    assert groq.calls == []  # deterministic pre-filter skipped the LLM entirely
    stored = memory.get_seen_email("<share@example.com>")
    assert stored is not None and stored["important"] is False
    # The triage prompt also tells the model to ignore these notices.
    assert "shared some Google Account data with" in email_watcher.TRIAGE_INSTRUCTION
    assert "security alerts" in email_watcher.TRIAGE_INSTRUCTION.lower()


def test_google_security_alerts_still_go_to_triage_and_stay_important():
    for index, (subject, body) in enumerate((
        ("Security alert", "A new sign-in on Windows. If this wasn't you, secure your account."),
        ("Your Google Account password was changed", "Your password was changed. If you didn't do this, reset it now."),
        ("2-Step Verification was turned off", "2-Step Verification was turned off for your account."),
    )):
        alert = sample_item(
            sender="Google <no-reply@accounts.google.com>", subject=subject, body=body,
            message_id=f"<security-{index}@example.com>",
        )
        assert is_google_data_sharing_notice(alert) is False
    alert = sample_item(
        sender="Google <no-reply@accounts.google.com>",
        subject="Security alert",
        body="A new sign-in on Windows. If this wasn't you, secure your account.",
        message_id="<alert@example.com>",
    )
    groq = FakeGroq(triage_json(True, "Google flagged a new sign-in to your account."))
    result = triage_and_record(alert, client=groq)
    assert result["important"] is True and len(groq.calls) == 1
    assert "Security alert" in groq.calls[0]["json"]["messages"][1]["content"]
    assert memory.get_seen_email("<alert@example.com>")["important"] is True


async def test_watcher_skips_google_data_sharing_notice_but_alerts_on_security_alert(monkeypatch):
    work = make_account("Work")
    inbox(
        work,
        email_raw(
            sender="Google <noreply-accounts@google.com>",
            subject="You shared some Google Account data with Reave",
            body="You shared some Google Account data with Reave.",
            message_id="<share@example.com>",
        ),
        email_raw(
            sender="Google <no-reply@accounts.google.com>",
            subject="Security alert",
            body="A new sign-in on Windows. If this wasn't you, secure your account.",
            message_id="<alert@example.com>",
        ),
    )
    _use_fake_imap(monkeypatch)
    groq = FakeGroq(triage_json(True, "Google flagged a new sign-in to your account."))
    watcher, sip, brain, clock = make_watcher(accounts=[work], triage_client=groq)

    # Newest first: the real security alert is triaged and announced.
    announced = await watcher.tick()
    assert isinstance(announced, FetchedEmail) and announced.message_id == "<alert@example.com>"
    assert len(groq.calls) == 1 and len(sip.calls) == 1
    assert memory.get_seen_email("<alert@example.com>")["important"] is True

    # After the announcement cooldown, the data-sharing notice is recorded as seen without any
    # Groq request or call.
    clock["now"] = NOW + timedelta(minutes=11)
    assert await watcher.tick() is None
    assert len(groq.calls) == 1 and len(sip.calls) == 1
    assert memory.get_seen_email("<share@example.com>")["important"] is False
    state = json.loads(Path(watcher.state_path).read_text(encoding="utf-8"))
    assert "<share@example.com>" in state["mailboxes"]["Work"]["seen"]


# --------------------------------------------------------------------------- system prompt mailbox list
def test_format_mailboxes_for_prompt_lists_names_and_addresses_but_never_passwords():
    accounts = [
        make_account("Gmail", user="ghilman.personal@gmail.com", password="gmail-secret-pw"),
        make_account("Support", user="support@reave.example", password="support-secret-pw"),
        make_account("Ghilman (GLIMAY)", user="ghilman@reave.example", password="glimay-secret-pw"),
    ]
    text = format_mailboxes_for_prompt(accounts)
    assert text.startswith(
        "CONFIGURED MAILBOXES\n"
        "- Gmail: ghilman.personal@gmail.com\n"
        "- Support: support@reave.example\n"
        "- Ghilman (GLIMAY): ghilman@reave.example\n"
    )
    for secret in ("gmail-secret-pw", "support-secret-pw", "glimay-secret-pw"):
        assert secret not in text
    assert 'When the caller says "my Gmail", "my Support mail" or similar' in text
    assert "never ask the caller to spell out their own address" in text
    assert "Use the mailbox name for check_emails and send_email" in text
    assert "do not read the addresses aloud unless the caller asks" in text
    # No accounts at all: the section still appears and says email is not set up.
    assert format_mailboxes_for_prompt([]) == (
        "CONFIGURED MAILBOXES\n"
        "No email mailboxes are configured yet, so email is not set up. "
        "If the caller asks about email, say so plainly."
    )


def test_format_mailboxes_for_prompt_reads_env_caches_and_refreshes_on_change(monkeypatch):
    monkeypatch.delenv("EMAIL_ACCOUNTS_JSON", raising=False)
    assert format_mailboxes_for_prompt().startswith(
        "CONFIGURED MAILBOXES\nNo email mailboxes are configured yet"
    )

    payload = [
        {"name": "Gmail", "imap_host": "imap.gmail.com", "user": "me@gmail.com", "pass": "gmail-app-pw"},
        {"name": "Support", "imap_host": "imap.support.example", "user": "help@support.example", "pass": "support-app-pw"},
    ]
    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", json.dumps(payload))
    first = format_mailboxes_for_prompt()
    assert "- Gmail: me@gmail.com" in first and "- Support: help@support.example" in first
    assert "gmail-app-pw" not in first and "support-app-pw" not in first
    assert format_mailboxes_for_prompt() == first  # cached while the env value is unchanged
    assert email_watcher._MAILBOX_PROMPT_CACHE["raw"] == json.dumps(payload)

    # Changing the env value refreshes the cached section on the next call.
    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", json.dumps([payload[0]]))
    updated = format_mailboxes_for_prompt()
    assert "- Gmail: me@gmail.com" in updated
    assert "help@support.example" not in updated
    assert "- Support:" not in updated

    # Invalid JSON means no mailboxes configured, never an exception.
    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", "not json")
    assert format_mailboxes_for_prompt().startswith(
        "CONFIGURED MAILBOXES\nNo email mailboxes are configured yet"
    )


# --------------------------------------------------------------------------- check_emails pacing and failures
class _FakeTime:
    def __init__(self):
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


class _SequenceGroq:
    """Returns queued (status_code, content) responses; a status of "error" raises instead."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers or {}, "json": json})
        status, content = self.responses.pop(0) if self.responses else (500, "no response queued")
        if status == "error":
            raise RuntimeError("groq down")
        return FakeResponse(status, {"choices": [{"message": {"content": content}}]})


def test_check_emails_text_caps_triage_pauses_between_requests_and_leaves_the_rest_for_the_watcher(monkeypatch):
    work = make_account("Work")
    personal = make_account("Personal")
    _use_fake_imap(monkeypatch)
    inbox(
        work,
        email_raw(sender="Old Work <old@example.com>", subject="Old news", message_id="<w1@example.com>"),
        email_raw(sender="Mid Work <mid@example.com>", subject="Mid news", message_id="<w2@example.com>"),
        email_raw(sender="New Work <new@example.com>", subject="New news", message_id="<w3@example.com>"),
    )
    inbox(
        personal,
        email_raw(sender="Ali Khan <ali@example.com>", subject="Dinner tonight?", message_id="<p1@example.com>"),
        email_raw(sender="Bank <alerts@bank.example>", subject="Card payment due", message_id="<p2@example.com>"),
    )
    fake_time = _FakeTime()
    monkeypatch.setattr(email_watcher, "time", fake_time)
    assert (CHECK_EMAILS_MAX_TRIAGE, CHECK_EMAILS_TRIAGE_PAUSE_SECONDS) == (3, 0.8)

    # Newest first in each mailbox: Work has w3, w2, w1 then Personal has p2, p1.
    client = FakeGroq(
        triage_json(True, "New Work says the server is down."),
        triage_json(False, "Mid Work sent a newsletter."),
        triage_json(True, "Old Work asked for the report."),
        triage_json(True, "The bank says your card payment is due on Friday."),
        triage_json(False, "Ali is just chatting."),
    )
    text = check_emails_text(None, accounts=[work, personal], now=NOW, client=client)
    # Only three new emails are sent to Groq during a live call, with a short pause between requests.
    assert len(client.calls) == 3
    assert fake_time.sleeps == [0.8, 0.8]
    assert text.startswith(
        "2 important unread emails in your mailboxes: "
        "1. From New Work <new@example.com> (Work): New Work says the server is down | "
        "2. From Old Work <old@example.com> (Work): Old Work asked for the report."
    )
    assert text.endswith(
        " 2 more new emails arrived just now and have not been checked yet; they will be checked again shortly."
    )
    assert memory.get_seen_email("<w3@example.com>")["important"] is True
    assert memory.get_seen_email("<w2@example.com>")["important"] is False
    assert memory.get_seen_email("<w1@example.com>")["important"] is True
    assert memory.is_email_seen("<p1@example.com>") is False
    assert memory.is_email_seen("<p2@example.com>") is False

    # A second check reuses the three stored triage results without asking Groq again or pausing;
    # only the two Personal emails are new, and they fit under the cap.
    fake_time.sleeps.clear()
    second_client = FakeGroq(
        triage_json(True, "The bank says your card payment is due on Friday."),
        triage_json(False, "Ali is just chatting."),
    )
    second = check_emails_text(None, accounts=[work, personal], now=NOW, client=second_client)
    assert len(second_client.calls) == 2
    assert fake_time.sleeps == [0.8]
    assert "3 important unread emails in your mailboxes" in second
    assert "The bank says your card payment is due on Friday" in second
    assert "has not been checked yet" not in second
    assert memory.is_email_seen("<p1@example.com>") is True and memory.is_email_seen("<p2@example.com>") is True


def test_check_emails_text_cap_uses_singular_pending_note_for_one_leftover(monkeypatch):
    work = make_account("Work")
    _use_fake_imap(monkeypatch)
    inbox(work, *(email_raw(message_id=f"<w{i + 1}@example.com>") for i in range(4)))
    fake_time = _FakeTime()
    monkeypatch.setattr(email_watcher, "time", fake_time)
    client = FakeGroq(*(triage_json(False, "A newsletter.") for _ in range(3)))
    text = check_emails_text(None, accounts=[work], now=NOW, client=client)
    assert len(client.calls) == 3 and fake_time.sleeps == [0.8, 0.8]
    assert text == (
        "No important unread emails in the Work mailbox in the last 24 hours, sir."
        " 1 more new email arrived just now and has not been checked yet; it will be checked again shortly."
    )
    # Oldest email (w1) stays unseen for the background watcher.
    assert memory.is_email_seen("<w1@example.com>") is False
    assert memory.is_email_seen("<w2@example.com>") is True


def test_check_emails_text_stops_after_a_triage_failure_and_leaves_mail_unseen(monkeypatch):
    work = make_account("Work")
    _use_fake_imap(monkeypatch)
    inbox(
        work,
        email_raw(sender="Old <old@example.com>", subject="Third", message_id="<w1@example.com>"),
        email_raw(sender="Mid <mid@example.com>", subject="Second", message_id="<w2@example.com>"),
        email_raw(sender="Ali Khan <ali@example.com>", subject="Dinner tonight?", message_id="<w3@example.com>"),
    )
    fake_time = _FakeTime()
    monkeypatch.setattr(email_watcher, "time", fake_time)
    # Newest first: w3 is important, w2 hits a 429, and w1 must never be sent to Groq at all.
    client = _SequenceGroq(
        (200, triage_json(True, "Ali asked if you are free for dinner tonight.")),
        (429, ""),
        (200, triage_json(True, "Third email should never be triaged now.")),
    )
    text = check_emails_text(None, accounts=[work], now=NOW, client=client)
    assert len(client.calls) == 2  # nothing is sent after the 429
    assert fake_time.sleeps == [0.8]  # one pause before the second request, none after the failure
    assert text.startswith(
        "1 important unread email in the Work mailbox: "
        "1. From Ali Khan <ali@example.com>: Ali asked if you are free for dinner tonight."
    )
    assert text.endswith(
        " 2 more new emails arrived just now and have not been checked yet; they will be checked again shortly."
    )
    assert memory.get_seen_email("<w3@example.com>")["important"] is True
    assert memory.is_email_seen("<w2@example.com>") is False  # never recorded as "not important"
    assert memory.is_email_seen("<w1@example.com>") is False


def test_check_emails_text_reports_unchecked_mail_when_every_triage_fails(monkeypatch):
    work = make_account("Work")
    _use_fake_imap(monkeypatch)
    inbox(
        work,
        email_raw(message_id="<w1@example.com>"),
        email_raw(message_id="<w2@example.com>"),
    )
    fake_time = _FakeTime()
    monkeypatch.setattr(email_watcher, "time", fake_time)
    client = _SequenceGroq(("error", ""), (200, triage_json(True, "Never reached.")))
    text = check_emails_text(None, accounts=[work], now=NOW, client=client)
    assert len(client.calls) == 1 and fake_time.sleeps == []
    assert text == (
        "No important unread emails in the Work mailbox in the last 24 hours, sir."
        " 2 more new emails arrived just now and have not been checked yet; they will be checked again shortly."
    )
    assert memory.is_email_seen("<w1@example.com>") is False
    assert memory.is_email_seen("<w2@example.com>") is False
