from __future__ import annotations

import ctypes
import http.client
import json
import logging
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from pc_bridge import server as bridge


# --------------------------------------------------------------------------- helpers
@contextmanager
def running_bridge(token: str = "test-bridge-token-0123456789", executor=None):
    """Run a real loopback BridgeHTTPServer on an ephemeral port with a fake executor."""
    calls: list = []

    def fake_executor(payload):
        calls.append(payload)
        return {"ok": True, "action": str(payload.get("action", "")), "message": "Done."}

    httpd = bridge.BridgeHTTPServer(("127.0.0.1", 0), token=token, executor=executor or fake_executor)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield port, calls
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def call(port, method, path, *, token=None, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        hdrs = dict(headers or {})
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        payload = None
        if body is not None:
            payload = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        response = conn.getresponse()
        raw = response.read()
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        return response.status, {k.lower(): v for k, v in response.getheaders()}, parsed
    finally:
        conn.close()


def raw_request(port, data: bytes):
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(data)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].decode("latin-1").split()[1])
    headers = {}
    for line in lines[1:]:
        key, _, value = line.decode("latin-1").partition(":")
        headers[key.strip().lower()] = value.strip()
    return status, headers, body


TOKEN = "test-bridge-token-0123456789"


# --------------------------------------------------------------------------- token handling
def test_token_from_env_requires_a_non_empty_token():
    with pytest.raises(bridge.BridgeConfigError) as info:
        bridge.token_from_env({})
    assert "PC_BRIDGE_TOKEN" in str(info.value)
    assert "python -c" in str(info.value)

    for blank in ("", "   ", "\t\n"):
        with pytest.raises(bridge.BridgeConfigError):
            bridge.token_from_env({"PC_BRIDGE_TOKEN": blank})

    # The legacy PC_BRIDGE_KEY name is a SIP-agent concern; the bridge itself only reads PC_BRIDGE_TOKEN.
    with pytest.raises(bridge.BridgeConfigError):
        bridge.token_from_env({"PC_BRIDGE_KEY": "legacy"})


def test_token_from_env_trims_and_rejects_embedded_whitespace():
    assert bridge.token_from_env({"PC_BRIDGE_TOKEN": "  abc123  "}) == "abc123"
    with pytest.raises(bridge.BridgeConfigError) as info:
        bridge.token_from_env({"PC_BRIDGE_TOKEN": "abc 123"})
    assert "spaces" in str(info.value)
    with pytest.raises(bridge.BridgeConfigError):
        bridge.token_from_env({"PC_BRIDGE_TOKEN": "abc\n123"})


def test_token_from_env_reads_the_process_environment(monkeypatch):
    monkeypatch.setenv("PC_BRIDGE_TOKEN", "env-token-xyz")
    assert bridge.token_from_env() == "env-token-xyz"
    monkeypatch.delenv("PC_BRIDGE_TOKEN")
    with pytest.raises(bridge.BridgeConfigError):
        bridge.token_from_env()


def test_token_matches_only_the_exact_bearer_header():
    assert bridge.token_matches("Bearer abc123", "abc123") is True
    assert bridge.token_matches("bearer abc123", "abc123") is True
    assert bridge.token_matches("  Bearer abc123  ", "abc123") is True
    assert bridge.token_matches("Bearer\tabc123", "abc123") is True

    for bad in (
        None,
        "",
        "abc123",
        "Basic abc123",
        "Token abc123",
        "Bearer",
        "Bearer ",
        "Bearer abc124",
        "Bearer abc123 extra",
        "Bearer abc1234",
        "Bearer  abc 123",
        "X-API-Key: abc123",
    ):
        assert bridge.token_matches(bad, "abc123") is False, bad
    # An empty expected token never matches anything.
    assert bridge.token_matches("Bearer ", "") is False
    assert bridge.token_matches("Bearer abc", "") is False


# --------------------------------------------------------------------------- URL validation
def test_validate_url_allows_only_well_formed_http_and_https():
    assert bridge.validate_url("https://example.com/path?q=1#frag") == "https://example.com/path?q=1#frag"
    assert bridge.validate_url("  http://example.com  ") == "http://example.com"
    assert bridge.validate_url("HTTPS://EXAMPLE.COM/") == "HTTPS://EXAMPLE.COM/"

    for bad in (
        "",
        "   ",
        "example.com",
        "javascript:alert(1)",
        "file:///C:/Windows/System32/cmd.exe",
        "ms-settings:privacy",
        "ftp://example.com/file",
        "mailto:someone@example.com",
        "data:text/html,<script>alert(1)</script>",
        "http://",
        "https:///path",
        "https://exa mple.com",
        "https://example.com/\nnext",
        "https://example.com/\x00",
        "https://example.com/" + "a" * 800,
        None,
        123,
        ["https://example.com"],
    ):
        with pytest.raises(bridge.BridgeError) as info:
            bridge.validate_url(bad)
        assert info.value.status == 400


# --------------------------------------------------------------------------- command normalization
def test_normalize_open_app_uses_a_strict_allowlist_and_aliases():
    assert bridge.normalize_command({"action": "OPEN_APP", "target": " Google Chrome "}) == {
        "action": "open_app", "target": "chrome", "text": "",
    }
    assert bridge.normalize_command({"action": "open_app", "target": "Windows Terminal"})["target"] == "terminal"
    assert bridge.normalize_command({"action": "open_app", "target": "vs code"})["target"] == "vscode"
    assert bridge.normalize_command({"action": "open_app", "target": "Files"})["target"] == "explorer"
    for app in bridge.ALLOWED_APPS:
        assert bridge.normalize_command({"action": "open_app", "target": app})["target"] == app

    for bad in ("", "cmd.exe", "powershell.exe", "notepad.exe", "evil", "notepad; calc", "chrome && calc", "..\\calc", None, 5):
        with pytest.raises(bridge.BridgeError) as info:
            bridge.normalize_command({"action": "open_app", "target": bad})
        assert "allowlist" in info.value.message


def test_normalize_open_url_requires_http_or_https():
    assert bridge.normalize_command({"action": "open_url", "target": "https://example.com"})["target"] == "https://example.com"
    assert bridge.normalize_command({"action": "open_url", "target": " http://example.com/x "})["target"] == "http://example.com/x"
    for bad in ("example.com", "javascript:alert(1)", "file:///C:/x", "", None):
        with pytest.raises(bridge.BridgeError):
            bridge.normalize_command({"action": "open_url", "target": bad})


def test_normalize_type_text_enforces_length_and_content():
    assert bridge.normalize_command({"action": "type_text", "text": "Hello world"}) == {
        "action": "type_text", "target": "", "text": "Hello world", "submit": False,
    }
    # Optional target = keyword of the window to focus first; optional submit = press Enter after.
    assert bridge.normalize_command({
        "action": "type_text", "text": "Build me a page\nwith dark mode", "target": "  freecode   app ", "submit": True,
    }) == {
        "action": "type_text", "target": "freecode app", "text": "Build me a page\nwith dark mode", "submit": True,
    }
    for truthy in (True, "true", "YES", 1, " Enter "):
        assert bridge.normalize_command({"action": "type_text", "text": "x", "submit": truthy})["submit"] is True
    for falsy in (False, "false", "no", 0, None, "", "maybe"):
        assert bridge.normalize_command({"action": "type_text", "text": "x", "submit": falsy})["submit"] is False
    assert bridge.normalize_command({"action": "type_text", "text": "x" * 3000})["text"] == "x" * 3000
    for bad in ("", "   ", "x" * 3001, "bad\x00text", None, 42):
        with pytest.raises(bridge.BridgeError):
            bridge.normalize_command({"action": "type_text", "text": bad})
    for bad_target in ("w" * (bridge.MAX_WINDOW_TARGET_LENGTH + 1), "bad\x07window"):
        with pytest.raises(bridge.BridgeError) as excinfo:
            bridge.normalize_command({"action": "type_text", "text": "hi", "target": bad_target})
        assert excinfo.value.status == 400


def test_normalize_press_keys_only_accepts_the_allowlist():
    assert bridge.normalize_command({"action": "press_keys", "target": "Control + Shift + T"})["target"] == "ctrl+shift+t"
    assert bridge.normalize_command({"action": "press_keys", "target": "Cmd + Space"})["target"] == "win+space"
    assert bridge.normalize_command({"action": "press_keys", "target": "WIN+D"})["target"] == "win+d"
    assert bridge.normalize_command({"action": "press_keys", "target": " alt + f4 "})["target"] == "alt+f4"

    for bad in (
        "", "win+r", "Win + R", "cmd+r", "command+r", "ctrl+alt+delete", "ctrl+alt+del",
        "alt+f4; calc", "f4", "ctrl", "a", "win+x", "x" * 100, None,
    ):
        with pytest.raises(bridge.BridgeError):
            bridge.normalize_command({"action": "press_keys", "target": bad})

    # The Run dialog shortcut is deliberately excluded from the allowlist itself.
    assert "win+r" not in bridge.ALLOWED_KEYS
    assert all("r" not in combo.split("+") for combo in bridge.ALLOWED_KEYS if combo.startswith("win+"))


def test_every_allowed_key_combo_is_mappable_to_windows_virtual_keys():
    for combo in bridge.ALLOWED_KEYS:
        tokens = combo.split("+")
        assert len(tokens) == len(set(tokens)), combo
        assert len(tokens) >= 1
        for token in tokens:
            assert bridge._key_vk(token) > 0, (combo, token)
    assert bridge._key_vk("f4") == 0x73
    assert bridge._key_vk("a") == ord("A")
    assert bridge._key_vk("7") == ord("7")
    for bad in ("!", "", "f5", "alt+ctrl", "ctrl+r"):
        with pytest.raises(bridge.BridgeError):
            bridge._key_vk(bad)


def test_normalize_media_maps_aliases_and_rejects_unknown_commands():
    assert bridge.normalize_command({"action": "media", "target": "play"})["target"] == "play_pause"
    assert bridge.normalize_command({"action": "media", "target": " Pause "})["target"] == "play_pause"
    assert bridge.normalize_command({"action": "media", "target": "play/pause"})["target"] == "play_pause"
    assert bridge.normalize_command({"action": "media", "target": "volume_up"})["target"] == "volume_up"
    assert bridge.normalize_command({"action": "media", "target": "Mute"})["target"] == "mute"
    for bad in ("", "nonsense", "eject", "format_disk", None):
        with pytest.raises(bridge.BridgeError):
            bridge.normalize_command({"action": "media", "target": bad})


def test_normalize_argumentless_actions_and_aliases():
    for action in ("status", "system_status", "lock"):
        assert bridge.normalize_command({"action": action, "target": "stray", "text": "stray"}) == {
            "action": action, "target": "", "text": "",
        }
    assert bridge.normalize_command({"action": "lock_pc"})["action"] == "lock"
    assert bridge.normalize_command({"action": "LOCK_WORKSTATION"})["action"] == "lock"
    assert bridge.normalize_command({"action": " status "})["action"] == "status"


def test_normalize_rejects_unknown_actions_and_bad_payloads():
    for bad in ("", "run_command", "shell", "exec", "shutdown", "restart", "delete_file", None, 7):
        with pytest.raises(bridge.BridgeError) as info:
            bridge.normalize_command({"action": bad})
        assert info.value.status == 400
    for payload in ([], "status", 5, None):
        with pytest.raises(bridge.BridgeError):
            bridge.normalize_command(payload)
    # Extra fields are ignored, never forwarded.
    command = bridge.normalize_command({"action": "status", "shell": "calc.exe", "cmd": "whoami"})
    assert command == {"action": "status", "target": "", "text": ""}


# --------------------------------------------------------------------------- execute_command
def test_execute_command_runs_the_matching_handler_with_the_normalized_command():
    seen = []

    def fake_open(command):
        seen.append(command)
        return {"ok": True, "message": f"Opened {command['target']}."}

    result = bridge.execute_command(
        {"action": "open_app", "target": "Google Chrome", "text": "ignored", "extra": "ignored"},
        handlers={"open_app": fake_open},
    )
    assert result == {"ok": True, "action": "open_app", "message": "Opened chrome."}
    assert seen == [{"action": "open_app", "target": "chrome", "text": ""}]


def test_execute_command_default_status_handler_has_no_side_effects():
    result = bridge.execute_command({"action": "status"})
    assert result == {"ok": True, "action": "status", "message": "Bridge is online and ready."}


def test_execute_command_requires_a_handler_and_validates_first():
    with pytest.raises(bridge.BridgeError) as info:
        bridge.execute_command({"action": "status"}, handlers={})
    assert info.value.status == 400

    called = []
    with pytest.raises(bridge.BridgeError):
        bridge.execute_command({"action": "open_app", "target": "evil"}, handlers={"open_app": lambda c: called.append(c) or {}})
    assert called == []


def test_execute_command_system_status_uses_collect_and_format(monkeypatch):
    fake_status = {
        "platform": "win32",
        "local_time": "2026-12-30T21:30:00+05:00",
        "timezone": "PKT",
        "battery": {"percent": 82, "plugged_in": True, "charging": False},
        "cpu_percent": 7,
        "memory": {"percent_used": 61, "total_mb": 16384, "available_mb": 6390},
    }
    monkeypatch.setattr(bridge, "collect_system_status", lambda: fake_status)
    monkeypatch.setattr(bridge, "format_status_message", lambda status: "Battery 82% (plugged in); CPU 7%.")
    result = bridge.execute_command({"action": "system_status"})
    assert result == {
        "ok": True, "action": "system_status", "message": "Battery 82% (plugged in); CPU 7%.", "system": fake_status,
    }


def test_execute_command_default_handlers_are_wired_to_windows_helpers(monkeypatch):
    recorded = {}

    def record(name, result=None):
        def handler(*args, **kwargs):
            recorded.setdefault(name, []).append((args, kwargs))
            return result
        return handler

    monkeypatch.setattr(bridge, "_launch_app", record("launch"))
    monkeypatch.setattr(bridge, "_open_url", record("url"))
    monkeypatch.setattr(bridge, "_type_text", record("type"))
    monkeypatch.setattr(bridge, "_press_keys", record("keys"))
    monkeypatch.setattr(bridge, "_send_media_key", record("media"))
    monkeypatch.setattr(bridge, "_lock_workstation", record("lock"))
    monkeypatch.setattr(bridge, "_focused_window_title", lambda: "")

    assert bridge.execute_command({"action": "open_app", "target": "notepad"})["message"] == "Opened Notepad."
    assert bridge.execute_command({"action": "open_url", "target": "https://example.com"})["message"].startswith("Opened")
    assert bridge.execute_command({"action": "type_text", "text": "hello"}) == {
        "ok": True, "action": "type_text", "message": "Typed 5 characters.",
        "characters": 5, "submitted": False,
    }
    assert bridge.execute_command({"action": "press_keys", "target": "ctrl+l"})["message"] == "Pressed ctrl+l."
    assert bridge.execute_command({"action": "media", "target": "mute"})["message"] == "Toggled mute."
    assert bridge.execute_command({"action": "lock"})["message"] == "Locked the laptop."
    assert recorded["launch"] == [(("notepad",), {})]
    assert recorded["url"] == [(("https://example.com",), {})]
    assert recorded["type"] == [(("hello",), {})]
    assert recorded["keys"] == [(("ctrl+l",), {})]
    assert recorded["media"] == [(("mute",), {})]
    assert recorded["lock"] == [((), {})]


# --------------------------------------------------------------------------- Windows helpers without side effects
@pytest.mark.parametrize("app", bridge.ALLOWED_APPS)
def test_launch_candidates_are_fixed_commands_for_each_allowed_app(app):
    candidates = bridge._launch_candidates(app)
    assert candidates
    for candidate in candidates:
        assert isinstance(candidate, list) and candidate
        assert all(isinstance(part, str) and part for part in candidate)
        assert candidate[0].lower().endswith((".exe", ".cmd", ".bat"))
    # Fixed lookup table: same input, same commands, and nothing request-controlled is involved.
    assert candidates == bridge._launch_candidates(app)


def test_resolve_app_command_handles_executables_and_cmd_shims(monkeypatch, tmp_path):
    # Absolute candidates are used when the file exists; a missing earlier candidate is skipped.
    real_exe = tmp_path / "fake-app.exe"
    real_exe.write_bytes(b"")
    missing_exe = tmp_path / "missing-app.exe"
    monkeypatch.setattr(bridge.shutil, "which", lambda name: None)
    monkeypatch.setattr(bridge, "_launch_candidates", lambda app: [[str(missing_exe)], [str(real_exe), "--flag"], ["fake-app.exe"]])
    assert bridge._resolve_app_command("notepad") == [str(real_exe), "--flag"]

    # Bare names are located on PATH; a batch shim runs through cmd.exe with fixed arguments only.
    monkeypatch.setattr(bridge, "_launch_candidates", lambda app: [["code.cmd"], ["code.exe"]])
    monkeypatch.setattr(bridge.shutil, "which", lambda name: r"C:\Users\me\AppData\Roaming\npm\code.cmd" if name == "code.cmd" else None)
    resolved = bridge._resolve_app_command("vscode")
    assert resolved[0].lower().endswith("cmd.exe")
    assert resolved[1] == "/c"
    assert resolved[2].endswith("code.cmd")

    # Nothing found raises a BridgeError that does not expose internals.
    monkeypatch.setattr(bridge, "_launch_candidates", lambda app: [[str(missing_exe)], ["missing-on-path.exe"]])
    monkeypatch.setattr(bridge.shutil, "which", lambda name: None)
    with pytest.raises(bridge.BridgeError) as info:
        bridge._resolve_app_command("thunderbird")
    assert "Could not find Thunderbird" in info.value.message


def test_launch_app_uses_a_new_console_only_for_terminal(monkeypatch):
    monkeypatch.setattr(bridge, "_resolve_app_command", lambda app: [f"{app}.exe"])
    calls = []
    monkeypatch.setattr(bridge, "_run_detached", lambda args, **kwargs: calls.append((args, kwargs)))
    bridge._launch_app("notepad")
    bridge._launch_app("terminal")
    assert calls == [(["notepad.exe"], {"new_console": False}), (["terminal.exe"], {"new_console": True})]


def test_run_detached_never_uses_a_shell(monkeypatch):
    monkeypatch.setattr(bridge.sys, "platform", "win32")
    popen_calls = []

    class FakePopen:
        def __init__(self, args, **kwargs):
            popen_calls.append((args, kwargs))

    monkeypatch.setattr(bridge.subprocess, "Popen", FakePopen)
    bridge._run_detached([r"C:\Windows\System32\notepad.exe"])
    args, kwargs = popen_calls[0]
    assert args == [r"C:\Windows\System32\notepad.exe"]
    assert kwargs["shell"] is False
    assert kwargs["close_fds"] is True
    assert kwargs["stdin"] is bridge.subprocess.DEVNULL
    if hasattr(bridge.subprocess, "CREATE_NEW_CONSOLE"):
        assert not kwargs["creationflags"] & bridge.subprocess.CREATE_NEW_CONSOLE
    bridge._run_detached(["powershell.exe", "-NoExit"], new_console=True)
    args, kwargs = popen_calls[1]
    assert args == ["powershell.exe", "-NoExit"]
    if hasattr(bridge.subprocess, "CREATE_NEW_CONSOLE"):
        assert kwargs["creationflags"] & bridge.subprocess.CREATE_NEW_CONSOLE

    def failing(args, **kwargs):
        raise OSError("nope")

    monkeypatch.setattr(bridge.subprocess, "Popen", failing)
    with pytest.raises(bridge.BridgeError) as info:
        bridge._run_detached(["notepad.exe"])
    assert info.value.status == 500


def test_run_detached_and_launch_refuse_non_windows(monkeypatch):
    monkeypatch.setattr(bridge.sys, "platform", "linux")
    with pytest.raises(bridge.BridgeError) as info:
        bridge._run_detached(["notepad.exe"])
    assert info.value.status == 400 and "Windows" in info.value.message


def test_open_url_uses_os_startfile_on_windows_and_revalidates(monkeypatch):
    opened = []
    monkeypatch.setattr(bridge.sys, "platform", "win32")
    monkeypatch.setattr(bridge.os, "startfile", opened.append, raising=False)
    bridge._open_url("https://example.com/a")
    assert opened == ["https://example.com/a"]
    with pytest.raises(bridge.BridgeError):
        bridge._open_url("javascript:alert(1)")
    assert opened == ["https://example.com/a"]


def test_open_url_falls_back_to_webbrowser_elsewhere(monkeypatch):
    opened = []
    monkeypatch.setattr(bridge.sys, "platform", "linux")
    monkeypatch.setattr(bridge.webbrowser, "open", lambda url, new=0: opened.append((url, new)) or True)
    bridge._open_url("https://example.com/b")
    assert opened == [("https://example.com/b", 2)]
    monkeypatch.setattr(bridge.webbrowser, "open", lambda url, new=0: False)
    with pytest.raises(bridge.BridgeError) as info:
        bridge._open_url("https://example.com/c")
    assert info.value.status == 500


def test_press_keys_and_media_map_to_virtual_keys(monkeypatch):
    sent = []
    monkeypatch.setattr(bridge, "_send_virtual_key", lambda vk, **kwargs: sent.append((vk, kwargs)))
    bridge._press_keys("ctrl+shift+t")
    bridge._press_keys("enter")
    bridge._send_media_key("play_pause")
    bridge._send_media_key("mute")
    assert sent == [
        (ord("T"), {"modifiers": (0x11, 0x10)}),
        (0x0D, {"modifiers": ()}),
        (0xB3, {}),
        (0xAD, {}),
    ]
    with pytest.raises(bridge.BridgeError):
        bridge._press_keys("win+r")
    with pytest.raises(bridge.BridgeError):
        bridge._send_media_key("eject")


# --------------------------------------------------------------------------- system status
def test_collect_system_status_gathers_available_parts(monkeypatch):
    monkeypatch.setattr(bridge, "_battery_status", lambda: {"percent": 82, "plugged_in": True, "charging": False})
    monkeypatch.setattr(bridge, "_cpu_percent", lambda: 7)
    monkeypatch.setattr(bridge, "_memory_status", lambda: {"percent_used": 61, "total_mb": 16384, "available_mb": 6390})
    monkeypatch.setattr(bridge, "_clock_status", lambda: {"local_time": "2026-12-30T21:30:00+05:00", "timezone": "PKT"})
    status = bridge.collect_system_status()
    assert status == {
        "platform": sys.platform,
        "local_time": "2026-12-30T21:30:00+05:00",
        "timezone": "PKT",
        "battery": {"percent": 82, "plugged_in": True, "charging": False},
        "cpu_percent": 7,
        "memory": {"percent_used": 61, "total_mb": 16384, "available_mb": 6390},
    }


def test_collect_system_status_omits_unavailable_parts(monkeypatch):
    monkeypatch.setattr(bridge, "_battery_status", lambda: None)
    monkeypatch.setattr(bridge, "_cpu_percent", lambda: None)
    monkeypatch.setattr(bridge, "_memory_status", lambda: None)
    monkeypatch.setattr(bridge, "_clock_status", lambda: {"local_time": "2026-12-30T21:30:00+05:00", "timezone": "PKT"})
    status = bridge.collect_system_status()
    assert status == {"platform": sys.platform, "local_time": "2026-12-30T21:30:00+05:00", "timezone": "PKT"}


def test_format_status_message_builds_one_spoken_sentence():
    assert bridge.format_status_message({
        "local_time": "2026-12-30T21:30:00+05:00",
        "battery": {"percent": 82, "plugged_in": True, "charging": False},
        "cpu_percent": 7,
        "memory": {"percent_used": 61},
    }) == "Battery 82% (plugged in); CPU 7%; RAM 61% used; local time 9:30 PM."

    assert bridge.format_status_message({
        "local_time": "2026-12-30T09:05:00+05:00",
        "battery": {"percent": 45, "plugged_in": False, "charging": False},
    }) == "Battery 45% (on battery); local time 9:05 AM."

    assert bridge.format_status_message({
        "battery": {"percent": 50, "plugged_in": True, "charging": True},
        "cpu_percent": 0,
    }) == "Battery 50% (plugged in), charging; CPU 0%."

    assert bridge.format_status_message({"battery": {"percent": None}, "local_time": "2026-12-30T00:05:00+05:00"}) == (
        "Battery level unknown; local time 12:05 AM."
    )
    # Desktop PCs report no battery at all; unparseable times are passed through plainly.
    assert bridge.format_status_message({"cpu_percent": 12, "local_time": "around noon"}) == "CPU 12%; local time around noon."
    assert bridge.format_status_message({}) == "The laptop status is unavailable."


# --------------------------------------------------------------------------- config helpers
def test_port_from_env_defaults_range_and_errors(monkeypatch):
    assert bridge.port_from_env({}) == 8765
    assert bridge.port_from_env({"PC_BRIDGE_PORT": ""}) == 8765
    assert bridge.port_from_env({"PC_BRIDGE_PORT": " 9000 "}) == 9000
    for bad in ("0", "65536", "-1", "abc", "80.5"):
        with pytest.raises(bridge.BridgeConfigError):
            bridge.port_from_env({"PC_BRIDGE_PORT": bad})
    monkeypatch.setenv("PC_BRIDGE_PORT", "9123")
    assert bridge.port_from_env() == 9123


def test_server_class_refuses_an_empty_token():
    with pytest.raises(bridge.BridgeConfigError):
        bridge.BridgeHTTPServer(("127.0.0.1", 0), token="")


def test_main_exits_with_code_2_when_the_token_is_missing(monkeypatch, capsys):
    monkeypatch.delenv("PC_BRIDGE_TOKEN", raising=False)
    assert bridge.main() == 2
    captured = capsys.readouterr()
    assert "Configuration error" in captured.err and "PC_BRIDGE_TOKEN" in captured.err


def test_main_exits_with_code_2_when_the_port_is_invalid(monkeypatch, capsys):
    monkeypatch.setenv("PC_BRIDGE_TOKEN", TOKEN)
    monkeypatch.setenv("PC_BRIDGE_PORT", "not-a-port")
    assert bridge.main() == 2
    assert "PC_BRIDGE_PORT" in capsys.readouterr().err


# --------------------------------------------------------------------------- HTTP: authentication
def test_health_requires_a_valid_bearer_token():
    with running_bridge() as (port, calls):
        status, headers, payload = call(port, "GET", "/health", token=TOKEN)
        assert status == 200
        assert headers["content-type"].startswith("application/json")
        assert headers["cache-control"] == "no-store"
        assert payload["ok"] is True
        assert payload["service"] == "jarvis-pc-bridge"
        assert payload["version"] == bridge.VERSION
        assert payload["message"] == "Bridge is online and ready."

        status, _, payload = call(port, "GET", "/status", token=TOKEN)
        assert status == 200 and payload["ok"] is True
        status, _, payload = call(port, "GET", "/health?probe=1", token=TOKEN)
        assert status == 200 and payload["ok"] is True

        for headers in (
            {},
            {"Authorization": ""},
            {"Authorization": "Bearer"},
            {"Authorization": "Bearer "},
            {"Authorization": f"Bearer {TOKEN}x"},
            {"Authorization": f"Bearer {TOKEN} extra"},
            {"Authorization": f"Basic {TOKEN}"},
            {"Authorization": f"Token {TOKEN}"},
            {"X-API-Key": TOKEN},
            {"X-API-Key": "legacy-key"},
        ):
            status, response_headers, payload = call(port, "GET", "/health", headers=headers)
            assert status == 401, headers
            assert response_headers["www-authenticate"].startswith("Bearer")
            assert payload == {"ok": False, "error": "Unauthorized"}
        assert calls == []


def test_every_route_and_verb_checks_auth_before_anything_else():
    with running_bridge() as (port, calls):
        targets = [
            ("GET", "/health"), ("GET", "/status"), ("GET", "/"), ("GET", "/action"), ("GET", "/nope"),
            ("POST", "/"), ("POST", "/action"), ("POST", "/run"), ("POST", "/command"), ("POST", "/nope"),
            ("PUT", "/action"), ("PATCH", "/health"), ("DELETE", "/action"), ("HEAD", "/health"), ("OPTIONS", "/"),
        ]
        for method, path in targets:
            for headers in ({}, {"Authorization": "Bearer wrong-token"}, {"X-API-Key": TOKEN}):
                status, response_headers, body = call(port, method, path, headers=headers, body=b'{"action":"status"}' if method == "POST" else None)
                assert status == 401, (method, path, headers)
                assert response_headers["www-authenticate"].startswith("Bearer")
                if method != "HEAD":
                    assert body == {"ok": False, "error": "Unauthorized"}
                else:
                    assert body is None
        # None of those unauthenticated requests reached the executor.
        assert calls == []


def test_authenticated_unknown_routes_and_verbs_are_404_or_405():
    with running_bridge() as (port, calls):
        status, _, payload = call(port, "GET", "/nope", token=TOKEN)
        assert status == 404 and payload == {"ok": False, "error": "Not found"}
        status, _, payload = call(port, "POST", "/nope", token=TOKEN, body={"action": "status"})
        assert status == 404 and payload == {"ok": False, "error": "Not found"}

        status, headers, payload = call(port, "GET", "/action", token=TOKEN)
        assert status == 405 and headers["allow"] == "POST"
        assert payload == {"ok": False, "error": "Method not allowed"}
        status, headers, payload = call(port, "GET", "/", token=TOKEN)
        assert status == 405 and headers["allow"] == "POST"

        for method in ("PUT", "PATCH", "DELETE", "OPTIONS"):
            status, headers, payload = call(port, method, "/action", token=TOKEN, body=b"{}" if method in ("PUT", "PATCH") else None)
            assert status == 405, method
            assert headers["allow"] == "GET, POST"
            assert payload == {"ok": False, "error": "Method not allowed"}

        status, headers, payload = call(port, "HEAD", "/health", token=TOKEN)
        assert status == 405 and payload is None
        assert calls == []


def test_the_token_is_never_written_to_the_bridge_logs(caplog):
    with running_bridge() as (port, _calls):
        with caplog.at_level(logging.INFO, logger="jarvis_pc_bridge"):
            status, _, _ = call(port, "GET", "/health", token=TOKEN)
            assert status == 200
            status, _, _ = call(port, "GET", "/health", token="wrong-token-value")
            assert status == 401
            status, _, _ = call(port, "POST", "/action", token=TOKEN, body={"action": "status"})
            assert status == 200
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "GET /health" in text and "POST /action" in text
    assert TOKEN not in text
    assert "wrong-token-value" not in text
    assert "Authorization" not in text


# --------------------------------------------------------------------------- HTTP: POST routes
def test_post_route_aliases_execute_one_action():
    with running_bridge() as (port, calls):
        for index, path in enumerate(("/", "/action", "/run", "/command", "/action/", "/action?x=1")):
            status, headers, payload = call(
                port, "POST", path, token=TOKEN, body={"action": "open_app", "target": "Google Chrome", "text": ""},
            )
            assert status == 200, path
            assert headers["cache-control"] == "no-store" and headers["x-content-type-options"] == "nosniff"
            assert payload == {"ok": True, "action": "open_app", "message": "Done."}
        assert calls == [{"action": "open_app", "target": "Google Chrome", "text": ""}] * 6


def test_post_passes_the_json_object_to_the_executor_untouched():
    with running_bridge() as (port, calls):
        original = {"action": "type_text", "target": "", "text": "héllo \u2603", "extra": {"nested": [1, 2]}}
        status, _, _ = call(port, "POST", "/action", token=TOKEN, body=original)
        assert status == 200
        assert calls == [original]


def test_post_rejects_missing_empty_malformed_and_oversized_bodies():
    with running_bridge() as (port, calls):
        # No Content-Length at all -> 411.
        status, _, body = raw_request(
            port,
            f"POST /action HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\nConnection: close\r\n\r\n".encode(),
        )
        assert status == 411 and json.loads(body)["ok"] is False

        # Empty body -> 400.
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body=b"")
        assert status == 400 and "empty" in payload["error"].lower()

        # Malformed Content-Length -> 400.
        status, _, body = raw_request(
            port,
            f"POST /action HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: nope\r\nConnection: close\r\n\r\n".encode(),
        )
        assert status == 400 and "Content-Length" in json.loads(body)["error"]

        # Invalid JSON / non-UTF-8 / non-object JSON -> 400.
        for raw in (b"{not json", b"\xff\xfe", b"[]", b'"status"', b"123", b"null"):
            status, _, payload = call(port, "POST", "/action", token=TOKEN, body=raw, headers={"Content-Type": "application/json"})
            assert status == 400, raw
            assert payload["ok"] is False and payload["error"]

        # Body larger than 32 KB -> 413, without reading or executing it.
        status, headers, body = raw_request(
            port,
            (
                f"POST /action HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {bridge.MAX_BODY_BYTES + 1}\r\nConnection: close\r\n\r\n"
            ).encode(),
        )
        assert status == 413 and "too large" in json.loads(body)["error"].lower()
        assert calls == []


def test_post_maps_bridge_errors_to_json_with_status():
    def executor(payload):
        action = payload.get("action")
        if action == "open_app":
            raise bridge.BridgeError("That application is not on the laptop bridge allowlist.", 400)
        if action == "open_url":
            raise bridge.BridgeError("Windows could not open the default browser (OSError).", 500)
        if action == "media":
            return {"ok": False, "error": "Volume is locked.", "message": "Volume is locked."}
        if action == "type_text":
            raise RuntimeError("secret internal detail that must not leak")
        return "plain string result"

    with running_bridge(executor=executor) as (port, _calls):
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "open_app", "target": "evil"})
        assert status == 400
        assert payload == {
            "ok": False, "error": "That application is not on the laptop bridge allowlist.",
            "message": "That application is not on the laptop bridge allowlist.",
        }

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "open_url", "target": "https://example.com"})
        assert status == 500 and payload["ok"] is False and "OSError" in payload["error"]

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "media", "target": "mute"})
        assert status == 400 and payload["error"] == "Volume is locked."

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "type_text", "text": "hi"})
        assert status == 500 and payload["ok"] is False
        assert "secret internal detail" not in json.dumps(payload)
        assert payload["message"] == "The laptop bridge failed to carry out that action."

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "status"})
        assert status == 200 and payload == {"ok": True, "message": "plain string result"}


def test_end_to_end_action_validation_and_dispatch_over_http(monkeypatch):
    recorded = []

    def fake_launch(app):
        recorded.append(("launch", app))

    def fake_type(text):
        recorded.append(("type", text))

    monkeypatch.setattr(bridge, "_launch_app", fake_launch)
    monkeypatch.setattr(bridge, "_type_text", fake_type)
    monkeypatch.setattr(bridge, "_focused_window_title", lambda: "")
    monkeypatch.setattr(bridge, "_lock_workstation", lambda: recorded.append(("lock",)))
    monkeypatch.setattr(bridge, "collect_system_status", lambda: {"platform": "win32", "local_time": "2026-12-30T21:30:00+05:00"})
    monkeypatch.setattr(bridge, "format_status_message", lambda status: "local time 9:30 PM.")

    with running_bridge(executor=bridge.execute_command) as (port, _calls):
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "open_app", "target": "Notepad"})
        assert status == 200 and payload == {"ok": True, "action": "open_app", "message": "Opened Notepad."}
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "type_text", "text": "hello sir"})
        assert status == 200 and payload == {
            "ok": True, "action": "type_text", "message": "Typed 9 characters.",
            "characters": 9, "submitted": False,
        }
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "lock_pc"})
        assert status == 200 and payload == {"ok": True, "action": "lock", "message": "Locked the laptop."}
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "system_status"})
        assert status == 200 and payload["message"] == "local time 9:30 PM." and payload["system"]["platform"] == "win32"
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "status"})
        assert status == 200 and payload["message"] == "Bridge is online and ready."

        # Rejections happen inside the bridge and never reach the OS helpers.
        for body in (
            {"action": "run_command", "target": "whoami"},
            {"action": "open_app", "target": "cmd.exe"},
            {"action": "open_url", "target": "file:///C:/Windows/System32/cmd.exe"},
            {"action": "press_keys", "target": "win+r"},
            {"action": "media", "target": "eject"},
            {"action": "type_text", "text": "x" * 3001},
        ):
            status, _, payload = call(port, "POST", "/action", token=TOKEN, body=body)
            assert status == 400, body
            assert payload["ok"] is False and payload["error"] and payload["message"] == payload["error"]
    assert recorded == [("launch", "notepad"), ("type", "hello sir"), ("lock",)]


# --------------------------------------------------------------------------- close_tab / hibernate / sleep
class FakeControl:
    """Minimal stand-in for a uiautomation control used by the close_tab tests."""

    def __init__(
        self,
        type_name,
        name="",
        *,
        class_name="",
        children=(),
        invoke_fails=False,
        click_fails=False,
        selected=None,
    ):
        self.ControlTypeName = type_name
        self.Name = name
        self.ClassName = class_name
        self._children = list(children)
        self.invoke_fails = invoke_fails
        self.click_fails = click_fails
        self.selected = selected
        self.invoked = 0
        self.clicked = 0

    def GetChildren(self):
        return list(self._children)

    def GetInvokePattern(self):
        def invoke():
            self.invoked += 1
            if self.invoke_fails:
                raise RuntimeError("invoke failed")
        return SimpleNamespace(Invoke=invoke)

    def Click(self, simulateMove=True):
        self.clicked += 1
        if self.click_fails:
            raise RuntimeError("click failed")

    def GetSelectionItemPattern(self):
        if self.selected is None:
            raise AttributeError("no selection pattern")
        return SimpleNamespace(IsSelected=self.selected)


def fake_tab(title, *, close_button=True, selected=None, invoke_fails=False, click_fails=False):
    children = []
    if close_button:
        children.append(FakeControl(
            "ButtonControl", "Close", class_name="TabCloseButton", invoke_fails=invoke_fails, click_fails=click_fails,
        ))
    return FakeControl("TabItemControl", title, children=children, selected=selected, click_fails=click_fails)


def chrome_window(*tabs, title="Google Chrome"):
    return FakeControl("WindowControl", title, class_name=bridge.CHROME_WINDOW_CLASS, children=[
        FakeControl("TabControl", "", children=list(tabs)),
    ])


def fake_auto(*windows):
    root = FakeControl("PaneControl", "Desktop", children=list(windows))
    return SimpleNamespace(GetRootControl=lambda: root)


def patch_close_tab(monkeypatch, auto):
    pressed = []
    monkeypatch.setattr(bridge, "_require_windows", lambda what: None)
    monkeypatch.setattr(bridge, "_uiautomation", lambda: auto)
    monkeypatch.setattr(bridge, "_press_keys", lambda combo: pressed.append(combo))
    return pressed


def test_normalize_close_tab_and_power_actions():
    assert bridge.normalize_command({"action": "close_tab", "target": "  ChatGPT   tab ", "text": "ignored"}) == {
        "action": "close_tab", "target": "ChatGPT tab", "text": "",
    }
    assert bridge.normalize_command({"action": " CLOSE_TAB ", "target": "gmail"})["target"] == "gmail"
    for bad in ("", "   ", "x" * (bridge.MAX_TAB_TARGET_LENGTH + 1), "tab\x00name", "tab\x07name"):
        with pytest.raises(bridge.BridgeError) as excinfo:
            bridge.normalize_command({"action": "close_tab", "target": bad})
        assert excinfo.value.status == 400 and excinfo.value.message
    # hibernate and sleep are argument-less actions like lock and status.
    for action in ("hibernate", "sleep"):
        assert action in bridge.ACTIONS
        assert bridge.normalize_command({"action": action, "target": "stray", "text": "stray"}) == {
            "action": action, "target": "", "text": "",
        }
    assert {"close_tab", "hibernate", "sleep"} <= set(bridge.ACTIONS)


def test_close_tab_invokes_only_the_matching_tabs_own_close_button(monkeypatch):
    gmail = fake_tab("Inbox - Gmail")
    chatgpt = fake_tab("ChatGPT - Google Chrome")
    youtube = fake_tab("(130) YouTube")
    other_app_tab = fake_tab("ChatGPT in another app")
    chrome = chrome_window(gmail, chatgpt, youtube)
    other_app = FakeControl("WindowControl", "Other app", class_name="NotChrome", children=[other_app_tab])
    auto = fake_auto(other_app, FakeControl("WindowControl", "freecode", class_name=bridge.CHROME_WINDOW_CLASS), chrome)
    pressed = patch_close_tab(monkeypatch, auto)

    # Only real Chrome windows are searched (other apps may share Chrome's window class but have no tabs).
    root = auto.GetRootControl()
    windows = bridge._chrome_windows_from(root)
    assert windows == [root.GetChildren()[1], chrome]
    assert other_app not in windows
    tab, titles = bridge.find_chrome_tab("chatgpt", windows)
    assert tab is chatgpt and tab is not other_app_tab
    # Titles seen up to (and including) the match; it stops searching once it finds one.
    assert titles == ["Inbox - Gmail", "ChatGPT - Google Chrome"]
    # A keyword with no match lists every visible tab in Chrome, in order.
    missing, seen = bridge.find_chrome_tab("netflix", windows)
    assert missing is None and seen == ["Inbox - Gmail", "ChatGPT - Google Chrome", "(130) YouTube"]

    result = bridge.execute_command({"action": "close_tab", "target": "CHATGPT"})
    assert result == {
        "ok": True, "action": "close_tab", "message": 'Closed the tab "ChatGPT - Google Chrome".',
        "tab": "ChatGPT - Google Chrome", "method": "close_button",
    }
    # Exactly that tab's Close button was invoked; nothing was clicked and ctrl+w was never sent.
    chatgpt_close = chatgpt.GetChildren()[0]
    assert chatgpt_close.invoked == 1 and chatgpt_close.clicked == 0
    assert gmail.GetChildren()[0].invoked == 0 and youtube.GetChildren()[0].invoked == 0
    assert other_app_tab.GetChildren()[0].invoked == 0
    assert chatgpt.clicked == 0 and pressed == []


def test_close_tab_searches_every_chrome_window(monkeypatch):
    first = chrome_window(fake_tab("Inbox - Gmail"), title="Gmail - Google Chrome")
    youtube = fake_tab("(130) YouTube")
    second = chrome_window(fake_tab("New Tab"), youtube, title="New Tab - Google Chrome")
    pressed = patch_close_tab(monkeypatch, fake_auto(first, second))
    result = bridge.execute_command({"action": "close_tab", "target": "youtube"})
    assert result["ok"] is True and result["tab"] == "(130) YouTube"
    assert youtube.GetChildren()[0].invoked == 1 and pressed == []


def test_close_tab_without_a_match_never_presses_ctrl_w_and_lists_visible_tabs(monkeypatch):
    gmail = fake_tab("Inbox - Gmail")
    chatgpt = fake_tab("ChatGPT - Google Chrome")
    long_title = "Billing | Fish Audio | Best AI Text To Speech & Free Voice Cloning"
    billing = fake_tab(long_title)
    pressed = patch_close_tab(monkeypatch, fake_auto(chrome_window(gmail, chatgpt, billing)))

    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "close_tab", "target": "netflix"})
    message = excinfo.value.message
    assert excinfo.value.status == 400
    assert 'No open Chrome tab matches "netflix"' in message
    assert "so I did not press Ctrl+W" in message
    assert "Visible tabs: Inbox - Gmail, ChatGPT - Google Chrome, Billing | Fish Audio | Best AI Text To..." in message
    # Nothing was clicked, selected or closed, and ctrl+w was never sent.
    assert pressed == []
    assert all(tab.clicked == 0 for tab in (gmail, chatgpt, billing))
    assert all(tab.GetChildren()[0].invoked == 0 for tab in (gmail, chatgpt, billing))


def test_tab_not_found_message_truncates_long_lists_and_handles_no_tabs(monkeypatch):
    titles = [f"Tab {i} " + "with a fairly long descriptive title that keeps going" for i in range(1, 13)]
    message = bridge._tab_not_found_message("netflix", titles)
    assert message.startswith('No open Chrome tab matches "netflix", so I did not press Ctrl+W.')
    assert "more" in message and "..." in message
    listing = bridge._format_tab_list(titles)
    assert len(listing) <= bridge.MAX_TAB_MESSAGE_LENGTH
    assert len(message) <= bridge.MAX_TAB_MESSAGE_LENGTH + 120
    # No tab is dropped when there are only a few: all of them are listed.
    few = titles[:3]
    assert bridge._format_tab_list(few) == ", ".join(bridge._short_tab_title(x) for x in few)
    assert "more" not in bridge._format_tab_list(few)
    # Titles are cut on a word boundary with an ellipsis, never mid-word.
    short = bridge._short_tab_title("Billing | Fish Audio | Best AI Text To Speech & Free Voice Cloning")
    assert len(short) <= bridge.MAX_TAB_TITLE_LENGTH and short.endswith("...") and short[:-3].split(" ")[-1] == "To"
    assert bridge._short_tab_title("  Inbox   -  Gmail ") == "Inbox - Gmail"
    assert bridge._short_tab_title("x" * 100) == "x" * (bridge.MAX_TAB_TITLE_LENGTH - 3) + "..."

    none = bridge._tab_not_found_message("netflix", [])
    assert "did not press Ctrl+W" in none and "could not see any open tabs" in none


def test_close_tab_reports_no_tabs_when_chrome_is_not_open(monkeypatch):
    pressed = patch_close_tab(monkeypatch, fake_auto(FakeControl("WindowControl", "Notepad", class_name="Notepad")))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "close_tab", "target": "chatgpt"})
    assert excinfo.value.status == 400
    assert "could not see any open tabs in Google Chrome" in excinfo.value.message
    assert pressed == []


def test_close_tab_falls_back_to_ctrl_w_only_after_the_tab_is_confirmed_selected(monkeypatch):
    events = []
    selected_tab = fake_tab("ChatGPT - Google Chrome", close_button=False, selected=False)

    def record_click(self, simulateMove=True):
        events.append("click")
        self.clicked += 1
        # Clicking the tab selects it, as Chrome does.
        if self is selected_tab:
            self.selected = True

    monkeypatch.setattr(FakeControl, "Click", record_click)
    pressed = patch_close_tab(monkeypatch, fake_auto(chrome_window(selected_tab)))
    monkeypatch.setattr(bridge, "_press_keys", lambda combo: (events.append(("press", combo)), pressed.append(combo)))

    result = bridge.execute_command({"action": "close_tab", "target": "chatgpt"})
    assert result == {
        "ok": True, "action": "close_tab", "message": 'Closed the tab "ChatGPT - Google Chrome".',
        "tab": "ChatGPT - Google Chrome", "method": "ctrl+w",
    }
    assert events == ["click", ("press", "ctrl+w")]

    # If the tab is not selected after the click, ctrl+w must not be pressed.
    unselected = fake_tab("Docs - Google Chrome", close_button=False, selected=False)
    pressed = patch_close_tab(monkeypatch, fake_auto(chrome_window(unselected)))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "close_tab", "target": "docs"})
    assert "could not confirm it was selected, so I did not press Ctrl+W" in excinfo.value.message
    assert unselected.clicked == 1 and pressed == []

    # If the selection pattern is unavailable, ctrl+w must not be pressed either.
    no_pattern = fake_tab("Docs - Google Chrome", close_button=False, selected=None)
    pressed = patch_close_tab(monkeypatch, fake_auto(chrome_window(no_pattern)))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "close_tab", "target": "docs"})
    assert "could not confirm it was selected" in excinfo.value.message
    assert no_pattern.clicked == 1 and pressed == []

    # If clicking the tab fails, ctrl+w must not be pressed.
    failing = fake_tab("Docs - Google Chrome", close_button=False, selected=True, click_fails=True)
    pressed = patch_close_tab(monkeypatch, fake_auto(chrome_window(failing)))
    monkeypatch.setattr(FakeControl, "Click", lambda self, simulateMove=True: (_ for _ in ()).throw(RuntimeError("click failed")))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "close_tab", "target": "docs"})
    assert "would not select the tab" in excinfo.value.message and "did not press Ctrl+W" in excinfo.value.message
    assert pressed == []


def test_close_tab_close_button_failure_falls_back_to_click_and_never_ctrl_w(monkeypatch):
    broken = fake_tab("ChatGPT - Google Chrome", invoke_fails=True, selected=True)
    pressed = patch_close_tab(monkeypatch, fake_auto(chrome_window(broken)))
    result = bridge.execute_command({"action": "close_tab", "target": "chatgpt"})
    assert result["ok"] is True and result["method"] == "close_button"
    close_button = broken.GetChildren()[0]
    assert close_button.invoked == 1 and close_button.clicked == 1
    assert broken.clicked == 0 and pressed == []

    # If neither the Close button nor its fallback click works, the tab is not closed and ctrl+w is not sent.
    dead = fake_tab("ChatGPT - Google Chrome", invoke_fails=True, click_fails=True, selected=True)
    pressed = patch_close_tab(monkeypatch, fake_auto(chrome_window(dead)))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "close_tab", "target": "chatgpt"})
    assert excinfo.value.status == 500
    assert "Chrome would not close the tab" in excinfo.value.message
    assert pressed == []


def test_close_tab_reports_a_clear_hint_when_uiautomation_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "uiautomation", None)
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._uiautomation()
    assert excinfo.value.status == 500
    assert "uiautomation" in excinfo.value.message and "pip install" in excinfo.value.message
    # close_tab surfaces the same hint instead of crashing or pressing ctrl+w.
    pressed = []
    monkeypatch.setattr(bridge, "_require_windows", lambda what: None)
    monkeypatch.setattr(bridge, "_press_keys", lambda combo: pressed.append(combo))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.close_chrome_tab("chatgpt")
    assert "uiautomation" in excinfo.value.message and pressed == []


def test_execute_command_power_and_close_tab_handlers_are_wired(monkeypatch):
    recorded = []
    monkeypatch.setattr(bridge, "_hibernate_pc", lambda: recorded.append("hibernate"))
    monkeypatch.setattr(bridge, "_sleep_pc", lambda: recorded.append("sleep"))
    monkeypatch.setattr(
        bridge, "close_chrome_tab",
        lambda target: recorded.append(("close_tab", target)) or {
            "ok": True, "message": 'Closed the tab "ChatGPT - Google Chrome".', "tab": "ChatGPT - Google Chrome",
        },
    )
    assert bridge.execute_command({"action": "hibernate"}) == {
        "ok": True, "action": "hibernate", "message": "Hibernating the laptop.",
    }
    assert bridge.execute_command({"action": "sleep"}) == {
        "ok": True, "action": "sleep", "message": "Putting the laptop to sleep.",
    }
    closed = bridge.execute_command({"action": "close_tab", "target": "chatgpt"})
    assert closed["ok"] is True and closed["action"] == "close_tab" and closed["tab"] == "ChatGPT - Google Chrome"
    assert recorded == ["hibernate", "sleep", ("close_tab", "chatgpt")]


def test_hibernate_runs_shutdown_with_the_fixed_h_argument_and_reports_errors(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((list(args), kwargs))
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    real_require_windows = bridge._require_windows
    monkeypatch.setattr(bridge, "_require_windows", lambda what: None)
    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    bridge._hibernate_pc()
    args, kwargs = calls[0]
    assert args[0].lower().endswith("shutdown.exe") or args[0].lower() == "shutdown"
    assert args[1:] == ["/h"]  # fixed argument, never request data
    assert kwargs["shell"] is False and kwargs["check"] is False and kwargs["timeout"] == 15

    # A non-zero exit code (for example hibernation disabled) is reported with Windows' own text.
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=1, stdout=b"", stderr=b"Hibernation is not enabled on this system.\r\n",
    ))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._hibernate_pc()
    assert excinfo.value.status == 500
    assert excinfo.value.message == "Windows could not hibernate the laptop: Hibernation is not enabled on this system."

    # A silent non-zero exit still names the exit code.
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=5, stdout=b"", stderr=b""))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._hibernate_pc()
    assert "exit code 5" in excinfo.value.message

    def boom(*a, **k):
        raise OSError("no shutdown.exe")

    monkeypatch.setattr(bridge.subprocess, "run", boom)
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._hibernate_pc()
    assert "could not hibernate the laptop (OSError)" in excinfo.value.message

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("shutdown.exe /h", 15)

    monkeypatch.setattr(bridge.subprocess, "run", slow)
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._hibernate_pc()
    assert "did not answer the request to hibernate the laptop in time" in excinfo.value.message

    # Outside Windows the action is refused before anything is run.
    called = []
    monkeypatch.setattr(bridge, "_require_windows", real_require_windows)
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: called.append(1))
    monkeypatch.setattr(bridge.sys, "platform", "linux")
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._hibernate_pc()
    assert "only supported on Windows" in excinfo.value.message and called == []


def test_sleep_pc_uses_the_windows_power_api(monkeypatch):
    monkeypatch.setattr(bridge.sys, "platform", "win32")
    recorded = []

    class FakePowerProf:
        def __init__(self, result=1, error=None):
            self.result = result
            self.error = error

            def set_suspend_state(*args):
                recorded.append(args)
                if error is not None:
                    raise error
                return result

            set_suspend_state.argtypes = None
            set_suspend_state.restype = None
            self.SetSuspendState = set_suspend_state

    current = {"dll": FakePowerProf(1)}
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error=False: (
        recorded.append(("dll", name)) or current["dll"]
    ), raising=False)

    bridge._sleep_pc()
    assert recorded[-1] == (0, 1, 0)  # sleep (not hibernate), forced, wake events enabled
    assert ("dll", "powrprof") in recorded

    current["dll"] = FakePowerProf(0)
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._sleep_pc()
    assert excinfo.value.status == 500 and "refused to put the laptop to sleep" in excinfo.value.message

    current["dll"] = FakePowerProf(error=OSError("no powrprof"))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._sleep_pc()
    assert "could not put the laptop to sleep (OSError)" in excinfo.value.message

    monkeypatch.setattr(bridge.sys, "platform", "linux")
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._sleep_pc()
    assert "only supported on Windows" in excinfo.value.message


def test_end_to_end_close_tab_hibernate_and_sleep_over_http(monkeypatch):
    monkeypatch.setattr(bridge, "_require_windows", lambda what: None)
    gmail = fake_tab("Inbox - Gmail")
    chatgpt = fake_tab("ChatGPT - Google Chrome")
    monkeypatch.setattr(bridge, "_uiautomation", lambda: fake_auto(chrome_window(gmail, chatgpt)))
    monkeypatch.setattr(bridge, "_hibernate_pc", lambda: None)
    monkeypatch.setattr(bridge, "_sleep_pc", lambda: None)

    with running_bridge(executor=bridge.execute_command) as (port, _calls):
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "close_tab", "target": "chatgpt"})
        assert status == 200
        assert payload == {
            "ok": True, "action": "close_tab", "message": 'Closed the tab "ChatGPT - Google Chrome".',
            "tab": "ChatGPT - Google Chrome", "method": "close_button",
        }
        assert chatgpt.GetChildren()[0].invoked == 1 and gmail.GetChildren()[0].invoked == 0

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "close_tab", "target": "netflix"})
        assert status == 400 and payload["ok"] is False
        assert 'No open Chrome tab matches "netflix"' in payload["error"]
        assert "did not press Ctrl+W" in payload["error"]
        assert "Inbox - Gmail, ChatGPT - Google Chrome" in payload["error"]
        assert payload["message"] == payload["error"]
        assert chatgpt.GetChildren()[0].invoked == 1

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "close_tab", "target": "  "})
        assert status == 400 and payload["ok"] is False and "which Chrome tab to close" in payload["error"]

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "hibernate"})
        assert status == 200 and payload == {"ok": True, "action": "hibernate", "message": "Hibernating the laptop."}
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "sleep"})
        assert status == 200 and payload == {"ok": True, "action": "sleep", "message": "Putting the laptop to sleep."}


# --------------------------------------------------------------------------- type_text paste / window focus / youtube_search
def fake_window(title, *, visible=True, active=True, handle=0, type_name="WindowControl"):
    """Minimal stand-in for a top-level UI Automation window control."""
    control = FakeControl(type_name, title)
    control.IsOffscreen = not visible
    control.NativeWindowHandle = handle
    control.activated = 0

    def set_active(waitTime=0.2):
        control.activated += 1
        return active

    control.SetActive = set_active
    return control


def test_type_text_pastes_through_the_clipboard_and_reports_characters_and_window(monkeypatch):
    copied = []
    keys = []
    sleeps = []
    monkeypatch.setattr(bridge, "_set_clipboard_text", lambda text: copied.append(text))
    monkeypatch.setattr(bridge, "_press_keys", lambda combo: keys.append(combo))
    monkeypatch.setattr(bridge.time, "sleep", lambda seconds: sleeps.append(seconds))

    # One clipboard copy plus a single allowlisted ctrl+v; no per-character keystrokes.
    payload = "Line one\nLine two with emoji \u2603 and \"quotes\""
    bridge._type_text(payload)
    assert copied == [payload]
    assert keys == ["ctrl+v"]
    assert sleeps == [bridge.CLIPBOARD_SETTLE_SECONDS]

    # A NUL character is refused before the clipboard is touched.
    copied.clear()
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._type_text("bad\x00text")
    assert excinfo.value.status == 400 and copied == [] and keys == ["ctrl+v"]

    # Without a target nothing is focused; the foreground window title is reported.
    monkeypatch.setattr(bridge, "_focused_window_title", lambda: "Untitled - Notepad")
    typed = bridge.execute_command({"action": "type_text", "text": "hello sir"})
    assert typed == {
        "ok": True, "action": "type_text", "message": 'Typed 9 characters into "Untitled - Notepad".',
        "characters": 9, "submitted": False, "window": "Untitled - Notepad",
    }
    assert keys == ["ctrl+v", "ctrl+v"] and len(copied) == 1

    # When the foreground window title cannot be read, the count is still reported.
    monkeypatch.setattr(bridge, "_focused_window_title", lambda: "")
    bare = bridge.execute_command({"action": "type_text", "text": "abc"})
    assert bare == {
        "ok": True, "action": "type_text", "message": "Typed 3 characters.",
        "characters": 3, "submitted": False,
    }


def test_focused_window_title_is_empty_off_windows(monkeypatch):
    monkeypatch.setattr(bridge.sys, "platform", "linux")
    assert bridge._focused_window_title() == ""


def test_type_text_focuses_the_matching_window_then_pastes_and_optionally_submits(monkeypatch):
    events = []
    notepad = fake_window("Untitled - Notepad")
    freecode = fake_window("freecode - agent workspace")
    taskbar = fake_window("Taskbar", type_name="PaneControl")
    hidden = fake_window("freecode hidden window", visible=False)
    auto = fake_auto(taskbar, notepad, hidden, freecode)
    monkeypatch.setattr(bridge, "_require_windows", lambda what: None)
    monkeypatch.setattr(bridge, "_uiautomation", lambda: auto)
    monkeypatch.setattr(bridge, "_set_clipboard_text", lambda text: events.append(("copy", text)))
    monkeypatch.setattr(bridge, "_press_keys", lambda combo: events.append(("press", combo)))
    monkeypatch.setattr(bridge.time, "sleep", lambda seconds: events.append(("sleep", seconds)))
    monkeypatch.setattr(bridge, "_focused_window_title", lambda: "should not be needed")

    text = "Build me a landing page\nwith dark mode"
    result = bridge.execute_command({"action": "type_text", "target": "  FREEcode ", "text": text, "submit": True})
    assert result == {
        "ok": True, "action": "type_text",
        "message": f'Typed {len(text)} characters into "freecode - agent workspace" and pressed Enter.',
        "characters": len(text), "submitted": True, "window": "freecode - agent workspace",
    }
    # Only the matching visible window is activated; it gets 0.3 s, then one paste and Enter.
    assert freecode.activated == 1 and notepad.activated == 0 and hidden.activated == 0
    assert events == [
        ("sleep", bridge.WINDOW_FOCUS_SETTLE_SECONDS),
        ("copy", text),
        ("sleep", bridge.CLIPBOARD_SETTLE_SECONDS),
        ("press", "ctrl+v"),
        ("sleep", bridge.SUBMIT_KEY_DELAY_SECONDS),
        ("press", "enter"),
    ]

    # submit defaults to false, so Enter is not pressed unless asked.
    events.clear()
    result = bridge.execute_command({"action": "type_text", "target": "notepad", "text": "draft"})
    assert result == {
        "ok": True, "action": "type_text", "message": 'Typed 5 characters into "Untitled - Notepad".',
        "characters": 5, "submitted": False, "window": "Untitled - Notepad",
    }
    assert notepad.activated == 1 and ("press", "enter") not in events
    assert events[-1] == ("press", "ctrl+v")


def test_type_text_fails_cleanly_when_the_target_or_focused_window_is_missing(monkeypatch):
    events = []
    notepad = fake_window("Untitled - Notepad")
    hidden = fake_window("freecode", visible=False, handle=0)
    auto = fake_auto(fake_window("Taskbar", type_name="PaneControl"), notepad, hidden)
    monkeypatch.setattr(bridge, "_require_windows", lambda what: None)
    monkeypatch.setattr(bridge, "_uiautomation", lambda: auto)
    monkeypatch.setattr(bridge, "_set_clipboard_text", lambda text: events.append(("copy", text)))
    monkeypatch.setattr(bridge, "_press_keys", lambda combo: events.append(("press", combo)))

    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "type_text", "target": "freecode", "text": "hello"})
    assert excinfo.value.status == 404
    message = excinfo.value.message
    assert message.startswith('No visible window matches "freecode", so I did not type anything.')
    # Only real visible windows are listed (not the taskbar or the hidden window); nothing is typed.
    assert "Untitled - Notepad" in message and "hidden" not in message and "Taskbar" not in message
    assert events == [] and hidden.activated == 0

    # When Windows refuses to bring the matched window to the front, nothing is typed either.
    stubborn = fake_window("freecode", active=False)
    monkeypatch.setattr(bridge, "_uiautomation", lambda: fake_auto(notepad, stubborn))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "type_text", "target": "freecode", "text": "hello"})
    assert excinfo.value.status == 500 and "would not bring it to the front" in excinfo.value.message
    assert stubborn.activated == 1 and events == []

    # No visible windows at all.
    monkeypatch.setattr(bridge, "_uiautomation", lambda: fake_auto())
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge.execute_command({"action": "type_text", "target": "notepad", "text": "hello"})
    assert excinfo.value.message == 'No visible window matches "notepad", so I did not type anything.'
    assert events == []


def test_youtube_search_opens_encoded_results_in_chrome_or_the_default_browser(monkeypatch):
    launches = []
    monkeypatch.setattr(
        bridge, "_resolve_app_command",
        lambda app: launches.append(("chrome", app)) or ["C:/Program Files/Google/Chrome/Application/chrome.exe"],
    )
    monkeypatch.setattr(bridge, "_run_detached", lambda args, **kwargs: launches.append(("run", list(args), kwargs)))

    result = bridge.execute_command({"action": "youtube_search", "text": "  lofi   beats & jazz "})
    url = "https://www.youtube.com/results?search_query=lofi+beats+%26+jazz"
    assert result == {
        "ok": True, "action": "youtube_search", "message": 'Searched YouTube for "lofi beats & jazz".',
        "query": "lofi beats & jazz", "url": url,
    }
    assert launches == [
        ("chrome", "chrome"),
        ("run", ["C:/Program Files/Google/Chrome/Application/chrome.exe", url], {}),
    ]

    # Non-ASCII queries are UTF-8 percent-encoded so YouTube receives them intact.
    result = bridge.execute_command({"action": "youtube_search", "text": "caf\u00e9 \u0917\u093e\u0928\u093e"})
    assert result["url"] == "https://www.youtube.com/results?search_query=caf%C3%A9+%E0%A4%97%E0%A4%BE%E0%A4%A8%E0%A4%BE"

    # When Chrome is not installed the default browser opens the same results URL.
    def no_chrome(app):
        raise bridge.BridgeError("Could not find Chrome on this laptop.", 400)

    opened = []
    monkeypatch.setattr(bridge, "_resolve_app_command", no_chrome)
    monkeypatch.setattr(bridge, "_open_url", lambda url: opened.append(url))
    result = bridge.execute_command({"action": "youtube_search", "text": "python tutorial"})
    assert opened == ["https://www.youtube.com/results?search_query=python+tutorial"]
    assert result["ok"] is True and result["query"] == "python tutorial"


def test_youtube_search_rejects_empty_long_and_control_queries():
    assert bridge.normalize_command({"action": "youtube_search", "text": "  lofi   beats "}) == {
        "action": "youtube_search", "target": "", "text": "lofi beats",
    }
    assert "youtube_search" in bridge.ACTIONS
    for bad in ("", "   ", "x" * (bridge.MAX_SEARCH_QUERY_LENGTH + 1), "bad\x07query", None, 42):
        with pytest.raises(bridge.BridgeError) as excinfo:
            bridge.normalize_command({"action": "youtube_search", "text": bad})
        assert excinfo.value.status == 400 and excinfo.value.message


def test_end_to_end_type_text_and_youtube_search_over_http(monkeypatch):
    events = []
    monkeypatch.setattr(bridge, "_require_windows", lambda what: None)
    notepad = fake_window("Untitled - Notepad")
    freecode = fake_window("freecode")
    monkeypatch.setattr(bridge, "_uiautomation", lambda: fake_auto(notepad, freecode))
    monkeypatch.setattr(bridge, "_set_clipboard_text", lambda text: events.append(("copy", text)))
    monkeypatch.setattr(bridge, "_press_keys", lambda combo: events.append(("press", combo)))
    monkeypatch.setattr(bridge.time, "sleep", lambda seconds: events.append(("sleep", seconds)))
    monkeypatch.setattr(
        bridge, "_resolve_app_command",
        lambda app: events.append(("resolve", app)) or ["C:/chrome.exe"],
    )
    monkeypatch.setattr(bridge, "_run_detached", lambda args, **kwargs: events.append(("run", list(args), kwargs)))

    with running_bridge(executor=bridge.execute_command) as (port, _calls):
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={
            "action": "type_text", "target": "freecode", "text": "fix the bug", "submit": True,
        })
        assert status == 200
        assert payload == {
            "ok": True, "action": "type_text", "message": 'Typed 11 characters into "freecode" and pressed Enter.',
            "characters": 11, "submitted": True, "window": "freecode",
        }
        assert freecode.activated == 1 and notepad.activated == 0

        # No such window: ok=false with a clear message and nothing typed.
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={
            "action": "type_text", "target": "spotify", "text": "hello",
        })
        assert status == 404 and payload["ok"] is False
        assert 'No visible window matches "spotify", so I did not type anything.' in payload["error"]
        assert "Untitled - Notepad, freecode" in payload["error"]
        assert payload["message"] == payload["error"]

        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={
            "action": "youtube_search", "text": "lofi beats",
        })
        assert status == 200
        assert payload == {
            "ok": True, "action": "youtube_search", "message": 'Searched YouTube for "lofi beats".',
            "query": "lofi beats", "url": "https://www.youtube.com/results?search_query=lofi+beats",
        }
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={"action": "youtube_search", "text": "  "})
        assert status == 400 and payload["ok"] is False and "nothing to search" in payload["error"].lower()
        status, _, payload = call(port, "POST", "/action", token=TOKEN, body={
            "action": "type_text", "target": "freecode", "text": "x" * 3001,
        })
        assert status == 400 and payload["ok"] is False

    assert events == [
        ("sleep", bridge.WINDOW_FOCUS_SETTLE_SECONDS),
        ("copy", "fix the bug"),
        ("sleep", bridge.CLIPBOARD_SETTLE_SECONDS),
        ("press", "ctrl+v"),
        ("sleep", bridge.SUBMIT_KEY_DELAY_SECONDS),
        ("press", "enter"),
        ("resolve", "chrome"),
        ("run", ["C:/chrome.exe", "https://www.youtube.com/results?search_query=lofi+beats"], {}),
    ]
