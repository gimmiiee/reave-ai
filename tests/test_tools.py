from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

import ddgs
from app import memory, tools

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _isolated_memory_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "memory.db"))


# --------------------------------------------------------------------------- get_current_time
def test_get_current_time_formats_pkt():
    moment = datetime(2026, 12, 29, 11, 5, tzinfo=UTC)  # 4:05 PM in Pakistan
    assert tools.get_current_time(moment) == "Tuesday, 29 December 2026, 4:05 PM PKT"
    midnight = datetime(2026, 12, 28, 19, 0, tzinfo=UTC)  # 12:00 AM next day in Pakistan
    assert tools.get_current_time(midnight) == "Tuesday, 29 December 2026, 12:00 AM PKT"
    morning = datetime(2026, 7, 1, 2, 30, tzinfo=UTC)  # 7:30 AM, PKT never observes DST
    assert tools.get_current_time(morning) == "Wednesday, 1 July 2026, 7:30 AM PKT"


def test_get_current_time_defaults_to_now():
    text = tools.get_current_time()
    assert text.endswith(" PKT")
    assert any(day in text for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))


# --------------------------------------------------------------------------- schemas
def test_tool_schemas_are_openai_compatible():
    names = [schema["function"]["name"] for schema in tools.TOOL_SCHEMAS]
    assert names == ["get_current_time", "web_search", "remember_fact", "forget_fact"]
    assert set(tools.TOOL_EXECUTORS) == set(names)
    for schema in tools.TOOL_SCHEMAS:
        assert schema["type"] == "function"
        function = schema["function"]
        assert function["description"]
        assert function["parameters"]["type"] == "object"
        assert function["parameters"]["additionalProperties"] is False
    required = {s["function"]["name"]: s["function"]["parameters"]["required"] for s in tools.TOOL_SCHEMAS}
    assert required == {
        "get_current_time": [],
        "web_search": ["query"],
        "remember_fact": ["fact"],
        "forget_fact": ["keyword"],
    }


# --------------------------------------------------------------------------- web_search
class FakeDDGS:
    calls: list[tuple] = []
    results: list = []
    error: Exception | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def text(self, query, **kwargs):
        FakeDDGS.calls.append((query, kwargs))
        if FakeDDGS.error is not None:
            raise FakeDDGS.error
        return FakeDDGS.results


@pytest.fixture
def fake_ddgs(monkeypatch):
    FakeDDGS.calls = []
    FakeDDGS.results = []
    FakeDDGS.error = None
    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)
    return FakeDDGS


def test_web_search_uses_ddgs_auto_backend_and_returns_three_compact_results(fake_ddgs):
    fake_ddgs.results = [
        {"title": "First result", "href": "https://one.example/a", "body": "First snippet text."},
        {"title": "Second result", "href": "https://two.example/b", "body": "x" * 400},
        {"title": "Third result", "href": "https://three.example/c", "body": "Third   snippet\nwith whitespace."},
        {"title": "Fourth result", "href": "https://four.example/d", "body": "Should never appear."},
    ]
    text = tools.web_search("  pakistan   cricket score ")
    assert fake_ddgs.calls == [("pakistan cricket score", {"backend": "auto", "max_results": 3})]
    lines = text.splitlines()
    assert len(lines) == 3
    assert lines[0] == "First result: First snippet text."
    assert lines[1].startswith("Second result: xxx")
    assert lines[1].endswith("...") and len(lines[1]) < 200
    assert lines[2] == "Third result: Third snippet with whitespace."
    assert "Fourth" not in text and "Should never appear" not in text
    assert "http" not in text  # URLs are never part of the output
    assert len(text) <= tools.MAX_SEARCH_CHARS + 3


def test_web_search_handles_failures_and_empty_results(fake_ddgs):
    assert "no search query" in tools.web_search("   ").lower()
    assert fake_ddgs.calls == []  # blank queries never hit the network

    fake_ddgs.results = []
    assert tools.web_search("anything") == "No search results were found."

    fake_ddgs.error = RuntimeError("rate limited")
    text = tools.web_search("anything")
    assert text.startswith("Web search failed (RuntimeError)")
    assert "could not look it up" in text


def test_web_search_catches_constructor_errors(monkeypatch):
    class BrokenDDGS:
        def __init__(self):
            raise OSError("network down")

    monkeypatch.setattr(ddgs, "DDGS", BrokenDDGS)
    text = tools.web_search("anything")
    assert text.startswith("Web search failed (OSError)")


# --------------------------------------------------------------------------- memory tools
def test_remember_and_forget_fact_use_sqlite():
    saved = tools.remember_fact("  The caller's favourite tea is cardamom chai. ")
    assert "Saved to memory" in saved and "cardamom chai" in saved
    rows = memory.list_memories()
    assert [row["fact"] for row in rows] == ["The caller's favourite tea is cardamom chai."]

    duplicate = tools.remember_fact("The caller's favourite tea is cardamom chai.")
    assert "number 1" in duplicate
    assert len(memory.list_memories()) == 1

    assert tools.forget_fact("CARDAMOM") == "Forgotten."
    assert memory.list_memories() == []
    assert tools.forget_fact("cardamom").startswith("No stored memory matched")

    tools.remember_fact("Fact one about the caller.")
    tools.remember_fact("Fact two about the caller.")
    assert tools.forget_fact("about the caller") == "Forgot 2 matching memories."


def test_remember_and_forget_fact_reject_blank_input():
    assert "empty" in tools.remember_fact("   ").lower()
    assert "empty" in tools.remember_fact(None).lower()
    assert "no keyword" in tools.forget_fact("   ").lower()
    assert memory.list_memories() == []


def test_memory_tool_errors_become_short_strings(monkeypatch):
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(memory, "save_memory", boom)
    monkeypatch.setattr(memory, "delete_memory", boom)
    assert "could not save" in tools.remember_fact("A fact.").lower()
    assert "could not update memory" in tools.forget_fact("fact").lower()


# --------------------------------------------------------------------------- dispatch
async def test_run_tool_dispatches_each_tool_and_never_raises(fake_ddgs, monkeypatch):
    fake_ddgs.results = [{"title": "Headline", "body": "Something happened."}]
    assert (await tools.run_tool("get_current_time", {})).endswith(" PKT")
    assert "Headline: Something happened." == await tools.run_tool("web_search", {"query": "news"})
    assert "Saved to memory" in await tools.run_tool("remember_fact", {"fact": "Likes filter coffee."})
    assert await tools.run_tool("forget_fact", {"keyword": "coffee"}) == "Forgotten."
    assert await tools.run_tool("launch_missiles", {}) == "Unknown tool: launch_missiles."

    def explode(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(tools, "web_search", explode)
    assert await tools.run_tool("web_search", {"query": "x"}) == "The web_search tool failed."


async def test_run_tool_only_forwards_expected_arguments(tmp_path, monkeypatch, fake_ddgs):
    # Model-supplied extras like db_path or now must be ignored.
    evil = tmp_path / "evil.db"
    result = await tools.run_tool(
        "remember_fact", {"fact": "Safe fact.", "db_path": str(evil), "now": "2000-01-01"}
    )
    assert "Saved to memory" in result
    assert not evil.exists()
    assert [row["fact"] for row in memory.list_memories()] == ["Safe fact."]

    assert "Search failed: no search query" in await tools.run_tool("web_search", {"query": None})
    clock = await tools.run_tool("get_current_time", {"now": "1999-01-01T00:00:00+00:00"})
    assert clock != "Friday, 1 January 1999, 5:00 AM PKT"  # a model-supplied "now" is ignored
