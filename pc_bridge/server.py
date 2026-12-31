#!/usr/bin/env python3
"""JARVIS Local PC Bridge for Windows.

A small HTTP bridge that lets JARVIS (on your server or through a tunnel) open allowlisted
apps and web pages, type text, press allowlisted key combinations, control media playback,
close a specific Chrome tab by title, hibernate or sleep the laptop, report basic system status
and lock the workstation. Only the optional close_tab action needs a third-party package
(uiautomation); everything else uses the Python standard library.

Security model:
- Listens on 127.0.0.1 only. Expose it through an HTTPS tunnel (Cloudflare Tunnel, Tailscale
  Funnel, ngrok) rather than binding to a LAN or public interface.
- Every request - including /health and unknown paths - must carry
  `Authorization: Bearer <PC_BRIDGE_TOKEN>`. The token comes from the PC_BRIDGE_TOKEN
  environment variable and is compared in constant time.
- There is no shell or "run command" action. Apps, URLs, media keys and key combinations are
  strict allowlists, and nothing from the request is ever passed to a shell.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable, Mapping
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

VERSION = "1.0.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
TOKEN_ENV = "PC_BRIDGE_TOKEN"
PORT_ENV = "PC_BRIDGE_PORT"

MAX_BODY_BYTES = 32 * 1024
MAX_URL_LENGTH = 800
MAX_TEXT_LENGTH = 3000
MAX_TARGET_LENGTH = 80
# close_tab searches for a case-insensitive substring of a Chrome tab title.
MAX_TAB_TARGET_LENGTH = 200
MAX_TAB_TITLE_LENGTH = 48
MAX_CLOSE_TAB_LIST = 8
MAX_TAB_MESSAGE_LENGTH = 260
CHROME_WINDOW_CLASS = "Chrome_WidgetWin_1"
CHROME_TAB_SEARCH_DEPTH = 8
CHROME_TAB_SEARCH_LIMIT = 600
# type_text accepts an optional window title keyword to focus first and pastes via the clipboard.
MAX_WINDOW_TARGET_LENGTH = 80
MAX_SEARCH_QUERY_LENGTH = 200
WINDOW_FOCUS_SETTLE_SECONDS = 0.3
CLIPBOARD_SETTLE_SECONDS = 0.12
SUBMIT_KEY_DELAY_SECONDS = 0.05
YOUTUBE_SEARCH_URL = "https://www.youtube.com/results?search_query="

# POST here to run an action. "/" keeps existing PC_BRIDGE_URL values (for example
# https://bridge.example.com or https://bridge.example.com/command) working unchanged.
POST_PATHS = frozenset({"/", "/action", "/run", "/command"})

APP_DISPLAY_NAMES = {
    "chrome": "Chrome",
    "thunderbird": "Thunderbird",
    "notepad": "Notepad",
    "calculator": "Calculator",
    "explorer": "File Explorer",
    "terminal": "Terminal",
    "vscode": "VS Code",
}
ALLOWED_APPS = tuple(APP_DISPLAY_NAMES)
APP_ALIASES = {
    "google chrome": "chrome",
    "chrome browser": "chrome",
    "mozilla thunderbird": "thunderbird",
    "mail": "thunderbird",
    "file explorer": "explorer",
    "files": "explorer",
    "command prompt": "terminal",
    "cmd": "terminal",
    "powershell": "terminal",
    "command line": "terminal",
    "windows terminal": "terminal",
    "visual studio code": "vscode",
    "vs code": "vscode",
    "code": "vscode",
}

ALLOWED_MEDIA = ("play_pause", "next", "previous", "volume_up", "volume_down", "mute")
MEDIA_MESSAGES = {
    "play_pause": "Toggled play/pause.",
    "next": "Skipped to the next track.",
    "previous": "Went back to the previous track.",
    "volume_up": "Turned the volume up.",
    "volume_down": "Turned the volume down.",
    "mute": "Toggled mute.",
}

# Only these exact key combinations are accepted. `win+r` (the Run dialog) and other
# shortcut-to-shell combinations are deliberately excluded, even though type_text exists.
ALLOWED_KEYS = frozenset({
    "enter", "esc", "tab", "space", "backspace", "delete", "insert",
    "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
    "ctrl+a", "ctrl+c", "ctrl+v", "ctrl+x", "ctrl+z", "ctrl+y", "ctrl+s", "ctrl+f",
    "ctrl+l", "ctrl+t", "ctrl+w", "ctrl+n", "ctrl+o", "ctrl+p",
    "ctrl+tab", "ctrl+shift+tab", "ctrl+shift+t", "ctrl+shift+n",
    "ctrl+pageup", "ctrl+pagedown",
    "alt+tab", "alt+shift+tab", "alt+f4", "alt+left", "alt+right",
    "win+d", "win+e", "win+l", "win+tab", "win+space",
    "win+up", "win+down", "win+left", "win+right",
    "shift+tab",
})

ACTIONS = (
    "open_app", "open_url", "type_text", "press_keys", "media", "close_tab", "youtube_search",
    "status", "system_status", "lock", "hibernate", "sleep",
)
ACTION_ALIASES = {"lock_pc": "lock", "lock_workstation": "lock"}

_BEARER_RE = re.compile(r"^Bearer[ \t]+(\S+)[ \t]*$", re.IGNORECASE)
_WINDOWS_VK = {
    "ctrl": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "esc": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "f4": 0x73,
}
_WINDOWS_MEDIA_VK = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "previous": 0xB1,
    "volume_up": 0xAF,
    "volume_down": 0xAE,
    "mute": 0xAD,
}

logger = logging.getLogger("jarvis_pc_bridge")


class BridgeConfigError(RuntimeError):
    """Raised when the bridge is not configured safely (for example, no token)."""


class BridgeError(Exception):
    """An action could not be carried out; reported to the caller as JSON."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- auth
def token_from_env(env: Mapping[str, str] | None = None) -> str:
    """Read and validate PC_BRIDGE_TOKEN. Refuses to return an empty token."""
    source = os.environ if env is None else env
    token = str(source.get(TOKEN_ENV, "") or "").strip()
    if not token:
        raise BridgeConfigError(
            f"{TOKEN_ENV} is not set. Create a long random token (for example: python -c "
            "\"import secrets; print(secrets.token_urlsafe(32))\") and set it before starting the bridge."
        )
    if any(ch.isspace() for ch in token):
        raise BridgeConfigError(f"{TOKEN_ENV} must not contain spaces or line breaks.")
    return token


def token_matches(authorization: str | None, expected_token: str) -> bool:
    """True only for `Authorization: Bearer <expected_token>` (constant-time compare)."""
    if not authorization or not expected_token:
        return False
    match = _BEARER_RE.match(authorization.strip())
    if match is None:
        return False
    return hmac.compare_digest(match.group(1).encode("utf-8"), expected_token.encode("utf-8"))


# --------------------------------------------------------------------------- validation
def validate_url(raw: Any) -> str:
    """Allow only well-formed http/https URLs (no file:, javascript:, ms-settings:, etc.)."""
    if not isinstance(raw, str):
        raise BridgeError("That web address does not look valid.")
    url = raw.strip()
    if not url or len(url) > MAX_URL_LENGTH:
        raise BridgeError("That web address does not look valid.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise BridgeError("That web address does not look valid.")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc or not parts.hostname:
        raise BridgeError("That web address does not look valid; only http and https URLs are allowed.")
    return url


def _as_bool(value: Any) -> bool:
    """Interpret an optional JSON boolean flag such as type_text's "submit"."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on", "enter", "submit")
    return False


def normalize_search_query(raw: Any, maximum: int = MAX_SEARCH_QUERY_LENGTH) -> str:
    """Collapse whitespace and validate a search query (no control characters, bounded length)."""
    if not isinstance(raw, str):
        raise BridgeError("There was nothing to search for.")
    query = " ".join(raw.split())
    if not query:
        raise BridgeError("There was nothing to search for.")
    if len(query) > maximum:
        raise BridgeError(f"That search is too long; keep it to at most {maximum} characters.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in query):
        raise BridgeError("That search contains characters the bridge cannot use.")
    return query


def normalize_command(payload: Any) -> dict:
    """Validate a JSON action into {action, target, text} (plus "submit" for type_text).

    Raises BridgeError(400) for invalid or unsafe commands.
    """
    if not isinstance(payload, dict):
        raise BridgeError("Request body must be a JSON object.")

    action = str(payload.get("action") or "").strip().lower()
    action = ACTION_ALIASES.get(action, action)
    if action not in ACTIONS:
        raise BridgeError("Unsupported action. The bridge only runs allowlisted laptop commands.")

    raw_target = payload.get("target")
    target = raw_target.strip() if isinstance(raw_target, str) else ""
    raw_text = payload.get("text")
    text = raw_text if isinstance(raw_text, str) else ""

    if action == "open_app":
        target = APP_ALIASES.get(target.lower(), target.lower())
        if target not in ALLOWED_APPS:
            raise BridgeError("That application is not on the laptop bridge allowlist.")
        return {"action": action, "target": target, "text": ""}

    if action == "open_url":
        return {"action": action, "target": validate_url(target), "text": ""}

    if action == "type_text":
        if not text.strip():
            raise BridgeError("There was nothing to type.")
        if len(text) > MAX_TEXT_LENGTH:
            raise BridgeError(f"Text is too long; the bridge types at most {MAX_TEXT_LENGTH} characters.")
        if "\x00" in text:
            raise BridgeError("Text contains characters the bridge cannot type.")
        # Optional: a keyword from the title of the window to focus before pasting.
        window = " ".join(target.split())
        if len(window) > MAX_WINDOW_TARGET_LENGTH:
            raise BridgeError(
                f"That window name is too long; use a keyword of at most {MAX_WINDOW_TARGET_LENGTH} characters."
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in window):
            raise BridgeError("That window name contains characters the bridge cannot search for.")
        return {"action": action, "target": window, "text": text, "submit": _as_bool(payload.get("submit"))}

    if action == "youtube_search":
        return {"action": action, "target": "", "text": normalize_search_query(text)}

    if action == "press_keys":
        combo = re.sub(r"\s+", "", target.lower())
        combo = combo.replace("command", "win").replace("cmd", "win").replace("control", "ctrl")
        if len(combo) > MAX_TARGET_LENGTH or combo not in ALLOWED_KEYS:
            raise BridgeError("That key combination is not on the laptop bridge allowlist.")
        return {"action": action, "target": combo, "text": ""}

    if action == "media":
        media = re.sub(r"\s+", "", target.lower())
        if media in ("play", "pause", "play/pause"):
            media = "play_pause"
        if media not in ALLOWED_MEDIA:
            raise BridgeError("Unsupported media command. Use play_pause, next, previous, volume_up, volume_down or mute.")
        return {"action": action, "target": media, "text": ""}

    if action == "close_tab":
        keyword = " ".join(target.split())
        if not keyword:
            raise BridgeError('Tell me which Chrome tab to close, for example "chatgpt".')
        if len(keyword) > MAX_TAB_TARGET_LENGTH:
            raise BridgeError(
                f"That tab name is too long; use a keyword of at most {MAX_TAB_TARGET_LENGTH} characters."
            )
        if any(ord(ch) < 32 for ch in keyword):
            raise BridgeError("That tab name contains characters the bridge cannot search for.")
        return {"action": action, "target": keyword, "text": ""}

    # status, system_status, lock, hibernate, sleep: no arguments.
    return {"action": action, "target": "", "text": ""}


# --------------------------------------------------------------------------- Windows helpers
def _require_windows(what: str) -> None:
    if sys.platform != "win32":
        raise BridgeError(f"{what} is only supported on Windows.", 400)


def _user32() -> Any:
    _require_windows("This action")
    import ctypes

    return ctypes.WinDLL("user32", use_last_error=True)


def _launch_candidates(app: str) -> list[list[str]]:
    """Return ordered, fixed command candidates for an allowlisted app. No user input is used."""
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    root = os.environ.get("SystemRoot", r"C:\Windows")
    candidates: list[list[str]] = []

    if app == "chrome":
        for base in (pf, pf86):
            candidates.append([str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")])
        if local:
            candidates.append([str(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")])
    elif app == "thunderbird":
        for base in (pf, pf86):
            candidates.append([str(Path(base) / "Mozilla Thunderbird" / "thunderbird.exe")])
    elif app == "notepad":
        candidates.append([str(Path(root) / "System32" / "notepad.exe")])
        candidates.append(["notepad.exe"])
    elif app == "calculator":
        candidates.append([str(Path(root) / "System32" / "calc.exe")])
        candidates.append(["calc.exe"])
    elif app == "explorer":
        candidates.append([str(Path(root) / "explorer.exe")])
        candidates.append(["explorer.exe"])
    elif app == "terminal":
        candidates.append(["wt.exe"])
        candidates.append(["powershell.exe", "-NoExit"])
        candidates.append(["cmd.exe", "/K"])
    elif app == "vscode":
        for base in (pf, pf86):
            candidates.append([str(Path(base) / "Microsoft VS Code" / "Code.exe")])
        if local:
            candidates.append([str(Path(local) / "Programs" / "Microsoft VS Code" / "Code.exe")])
        candidates.append(["code.exe"])
        candidates.append(["code.cmd"])
    return candidates


def _resolve_app_command(app: str) -> list[str]:
    """Find the executable for an allowlisted app, or raise BridgeError(400)."""
    names = [Path(item[0]).name for item in _launch_candidates(app)]
    for candidate in _launch_candidates(app):
        executable = candidate[0]
        path = Path(executable)
        if path.is_absolute():
            if path.is_file():
                return candidate
            continue
        found = shutil.which(executable)
        if found:
            resolved = Path(found)
            if resolved.suffix.lower() in (".cmd", ".bat"):
                # A batch shim (for example npm's code.cmd) must run through cmd.exe; the
                # command and all arguments are fixed constants, never request data.
                return [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(resolved), *candidate[1:]]
            return [str(resolved), *candidate[1:]]
    display = APP_DISPLAY_NAMES.get(app, app)
    raise BridgeError(f"Could not find {display} on this laptop ({', '.join(names)}).", 400)


def _run_detached(args: list[str], *, new_console: bool = False) -> None:
    """Start a fixed allowlisted command without a shell, detached from the bridge."""
    if sys.platform != "win32":
        raise BridgeError("Launching applications is only supported on Windows.", 400)
    flags = 0
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP
    if new_console and hasattr(subprocess, "CREATE_NEW_CONSOLE"):
        # Console programs such as PowerShell or Command Prompt need their own visible window.
        flags |= subprocess.CREATE_NEW_CONSOLE
    elif hasattr(subprocess, "DETACHED_PROCESS"):
        flags |= subprocess.DETACHED_PROCESS
    try:
        subprocess.Popen(
            args,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except OSError as exc:
        raise BridgeError(f"Windows could not start that application ({exc.__class__.__name__}).", 500) from exc


def _launch_app(app: str) -> None:
    command = _resolve_app_command(app)
    _run_detached(command, new_console=(app == "terminal"))


def _open_url(url: str) -> None:
    safe_url = validate_url(url)
    if sys.platform == "win32":
        try:
            os.startfile(safe_url)  # type: ignore[attr-defined]
        except OSError as exc:
            raise BridgeError(f"Windows could not open the default browser ({exc.__class__.__name__}).", 500) from exc
        return
    if not webbrowser.open(safe_url, new=2):
        raise BridgeError("Could not open the default browser on this system.", 500)


def _send_virtual_key(vk: int, *, modifiers: tuple[int, ...] = ()) -> None:
    """Press one virtual key with optional modifier keys held, then release everything."""
    import ctypes

    user32 = _user32()
    key_up = 0x0002
    try:
        for modifier in modifiers:
            user32.keybd_event(modifier, 0, 0, 0)
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, key_up, 0)
        for modifier in reversed(modifiers):
            user32.keybd_event(modifier, 0, key_up, 0)
    except Exception as exc:  # pragma: no cover - only on unusual Windows failures
        raise BridgeError("Windows could not send that key press.", 500) from exc


def _key_vk(token: str) -> int:
    if token in _WINDOWS_VK:
        return _WINDOWS_VK[token]
    if len(token) == 1 and token.isascii() and token.isalnum():
        return ord(token.upper())
    raise BridgeError("That key is not supported by the laptop bridge.")


def _press_keys(combo: str) -> None:
    if combo not in ALLOWED_KEYS:
        raise BridgeError("That key combination is not on the laptop bridge allowlist.")
    tokens = combo.split("+")
    codes = [_key_vk(token) for token in tokens]
    _send_virtual_key(codes[-1], modifiers=tuple(codes[:-1]))


def _send_media_key(media: str) -> None:
    if media not in _WINDOWS_MEDIA_VK:
        raise BridgeError("Unsupported media command.")
    _send_virtual_key(_WINDOWS_MEDIA_VK[media])


def _set_clipboard_text(text: str) -> None:
    """Copy Unicode text to the Windows clipboard (retrying briefly if another app holds it)."""
    import ctypes
    from ctypes import wintypes

    if "\x00" in text:
        raise BridgeError("Text contains characters the bridge cannot type.")
    user32 = _user32()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HANDLE]
    kernel32.GlobalFree.restype = wintypes.HANDLE

    cf_unicodetext = 13
    gmem_moveable = 0x0002
    # UTF-16 with a terminating NUL, so newlines, emoji and other special characters survive.
    data = text.encode("utf-16-le") + b"\x00\x00"

    opened = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        raise BridgeError("Windows would not open the clipboard; another app may be holding it.", 500)
    try:
        if not user32.EmptyClipboard():
            raise BridgeError("Windows would not clear the clipboard.", 500)
        handle = kernel32.GlobalAlloc(gmem_moveable, len(data))
        if not handle:
            raise BridgeError("Windows ran out of memory while copying the text.", 500)
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            raise BridgeError("Windows could not write the text to the clipboard.", 500)
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(cf_unicodetext, handle):
            kernel32.GlobalFree(handle)
            raise BridgeError("Windows could not put the text on the clipboard.", 500)
        # After a successful SetClipboardData the system owns the memory; it must not be freed here.
    finally:
        user32.CloseClipboard()


def _type_text(text: str) -> None:
    """Paste text into the focused window using the clipboard and Ctrl+V.

    Clipboard paste is much faster and more reliable than simulated per-character keystrokes:
    multiline prompts and special characters arrive intact and no keys are dropped. The paste
    itself is a single allowlisted ctrl+v key press, never shell input.
    """
    if "\x00" in text:
        raise BridgeError("Text contains characters the bridge cannot type.")
    _set_clipboard_text(text)
    time.sleep(CLIPBOARD_SETTLE_SECONDS)
    _press_keys("ctrl+v")


def _lock_workstation() -> None:
    user32 = _user32()
    if not user32.LockWorkStation():
        raise BridgeError("Windows refused to lock the workstation.", 500)


def _system32_executable(name: str) -> str:
    """Full path of a fixed Windows system tool such as shutdown.exe, or its PATH name."""
    root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(root) / "System32" / name
    if candidate.is_file():
        return str(candidate)
    return shutil.which(name) or name


def _decode_output(raw: Any) -> str:
    if isinstance(raw, (bytes, bytearray)):
        for encoding in ("utf-8", "mbcs", "cp1252"):
            try:
                return " ".join(bytes(raw).decode(encoding, errors="replace").split())
            except LookupError:
                continue
        return " ".join(bytes(raw).decode("utf-8", errors="replace").split())
    return " ".join(str(raw or "").split())


def _run_shutdown(args: list[str], what: str) -> None:
    """Run Windows shutdown.exe with fixed arguments (never request data) and no shell."""
    _require_windows(f"{what} the laptop")
    command = [_system32_executable("shutdown.exe"), *args]
    try:
        completed = subprocess.run(
            command,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(f"Windows did not answer the request to {what} the laptop in time.", 500) from exc
    except OSError as exc:
        raise BridgeError(f"Windows could not {what} the laptop ({exc.__class__.__name__}).", 500) from exc
    if completed.returncode != 0:
        detail = _decode_output(completed.stderr) or _decode_output(completed.stdout)
        suffix = f": {detail}" if detail else f" (exit code {completed.returncode})."
        raise BridgeError(f"Windows could not {what} the laptop{suffix}", 500)


def _hibernate_pc() -> None:
    """Hibernate the laptop with the fixed Windows command `shutdown /h` (no shell)."""
    _run_shutdown(["/h"], "hibernate")


def _sleep_pc() -> None:
    """Put the laptop to sleep (suspend, not hibernate) through the Windows power API."""
    _require_windows("Sleeping the laptop")
    import ctypes

    try:
        set_suspend_state = ctypes.WinDLL("powrprof", use_last_error=True).SetSuspendState
        set_suspend_state.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte]
        set_suspend_state.restype = ctypes.c_ubyte
        # bHibernate=False (sleep), bForce=True, bWakeupEventsDisabled=False.
        if not set_suspend_state(0, 1, 0):
            raise BridgeError("Windows refused to put the laptop to sleep.", 500)
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError(f"Windows could not put the laptop to sleep ({exc.__class__.__name__}).", 500) from exc


# --------------------------------------------------------------------------- Chrome tabs (UI Automation)
def _uiautomation() -> Any:
    """Import uiautomation lazily so only close_tab and window focus need the optional package."""
    try:
        import uiautomation as auto  # type: ignore[import-not-found]
    except Exception as exc:
        raise BridgeError(
            "Focusing a window or closing a Chrome tab needs the uiautomation package on the laptop. "
            "Run pip install -r pc_bridge/requirements.txt and restart the bridge.",
            500,
        ) from exc
    return auto


def _control_children(control: Any) -> list[Any]:
    try:
        return list(control.GetChildren() or [])
    except Exception:
        return []


def _control_type(control: Any) -> str:
    try:
        return str(control.ControlTypeName or "")
    except Exception:
        return ""


def _control_name(control: Any) -> str:
    try:
        name = control.Name
    except Exception:
        return ""
    return " ".join(str(name or "").split())


def _chrome_windows_from(root: Any) -> list[Any]:
    """Top-level Google Chrome windows as seen by UI Automation (read-only)."""
    windows: list[Any] = []
    for child in _control_children(root):
        try:
            if str(child.ClassName or "") == CHROME_WINDOW_CLASS:
                windows.append(child)
        except Exception:
            continue
    return windows


def _chrome_tabs(window: Any, *, max_depth: int = CHROME_TAB_SEARCH_DEPTH, limit: int = CHROME_TAB_SEARCH_LIMIT) -> list[Any]:
    """Return the TabItem controls inside one Chrome window (bounded walk, never clicks)."""
    tabs: list[Any] = []
    stack: list[tuple[Any, int]] = [(child, 1) for child in reversed(_control_children(window))]
    visited = 0
    while stack and visited < limit:
        control, depth = stack.pop()
        visited += 1
        if _control_type(control) == "TabItemControl":
            tabs.append(control)
            continue
        if depth < max_depth:
            stack.extend((child, depth + 1) for child in reversed(_control_children(control)))
    return tabs


def find_chrome_tab(
    target: str,
    windows: Any,
    *,
    max_depth: int = CHROME_TAB_SEARCH_DEPTH,
    limit: int = CHROME_TAB_SEARCH_LIMIT,
) -> tuple[Any | None, list[str]]:
    """Find the first TabItem whose title contains `target` (case-insensitive).

    Returns (matching_tab_or_None, visible_tab_titles). Read-only: nothing is clicked, selected
    or closed here.
    """
    needle = " ".join(str(target or "").split()).casefold()
    visible: list[str] = []
    for window in windows:
        for tab in _chrome_tabs(window, max_depth=max_depth, limit=limit):
            title = _control_name(tab)
            if title and title not in visible:
                visible.append(title)
            if needle and needle in title.casefold():
                return tab, visible
    return None, visible


def _short_tab_title(title: Any, limit: int = MAX_TAB_TITLE_LENGTH) -> str:
    """One-line tab title cut on a word boundary (with an ellipsis) so lists stay readable."""
    text = " ".join(str(title or "").split())
    if len(text) <= limit:
        return text
    cut = text[: max(1, limit - 3)].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip()
    return (cut or text[: max(1, limit - 3)].rstrip()) + "..."


def _format_tab_list(titles: Any, *, max_tabs: int = MAX_CLOSE_TAB_LIST, limit: int = MAX_TAB_MESSAGE_LENGTH) -> str:
    """Join visible tab titles into one short line, capped by count and length."""
    all_titles = list(titles)
    shown: list[str] = []
    for title in all_titles[:max_tabs]:
        candidate = shown + [_short_tab_title(title)]
        remaining = len(all_titles) - len(candidate)
        text = ", ".join(candidate) + (f", and {remaining} more" if remaining > 0 else "")
        if shown and len(text) > limit:
            break
        shown = candidate
    remaining = len(all_titles) - len(shown)
    return ", ".join(shown) + (f", and {remaining} more" if remaining > 0 else "")


def _tab_not_found_message(target: str, titles: Any) -> str:
    keyword = _short_tab_title(target, 40)
    if not list(titles):
        return (
            f'No open Chrome tab matches "{keyword}", so I did not press Ctrl+W. '
            "I could not see any open tabs in Google Chrome."
        )
    listing = _format_tab_list(titles)
    return (
        f'No open Chrome tab matches "{keyword}", so I did not press Ctrl+W. '
        f"Visible tabs: {listing}" + ("" if listing.endswith(".") else ".")
    )


def _tab_close_button(tab: Any) -> Any | None:
    """The tab's own Close button child when Chrome exposes one (TabCloseButton)."""
    for child in _control_children(tab):
        if _control_type(child) != "ButtonControl":
            continue
        try:
            class_name = str(child.ClassName or "")
        except Exception:
            class_name = ""
        if class_name == "TabCloseButton" or _control_name(child).lower() in ("close", "close tab"):
            return child
    return None


def _tab_is_selected(tab: Any) -> bool | None:
    """Selection state from the SelectionItem pattern, or None when it is unavailable."""
    try:
        pattern = tab.GetSelectionItemPattern()
    except Exception:
        return None
    if pattern is None:
        return None
    try:
        value = pattern.IsSelected
        if callable(value):
            value = value()
        return bool(value)
    except Exception:
        return None


def close_chrome_tab(target: str) -> dict:
    """Close the Chrome tab whose title contains `target` (case-insensitive substring).

    The matching tab's own Close button is invoked when Chrome exposes it, so background tabs
    close without touching the keyboard. Otherwise the tab is clicked, its selected state is
    verified, and only then is Ctrl+W sent. When no tab matches, Ctrl+W is never pressed and the
    visible tab titles are listed instead. Raises BridgeError with a clear message on failure.
    """
    _require_windows("Closing a Chrome tab")
    auto = _uiautomation()
    try:
        root = auto.GetRootControl()
    except Exception as exc:
        raise BridgeError(f"Windows UI Automation is not available ({exc.__class__.__name__}).", 500) from exc
    windows = _chrome_windows_from(root)
    tab, titles = find_chrome_tab(target, windows)
    if tab is None:
        raise BridgeError(_tab_not_found_message(target, titles), 400)

    title = _control_name(tab) or target
    short = _short_tab_title(title)
    close_button = _tab_close_button(tab)
    if close_button is not None:
        try:
            close_button.GetInvokePattern().Invoke()
        except Exception:
            try:
                close_button.Click(simulateMove=False)
            except Exception as exc:
                raise BridgeError(
                    f'Chrome would not close the tab "{short}" ({exc.__class__.__name__}).', 500
                ) from exc
        return {"ok": True, "message": f'Closed the tab "{short}".', "tab": title, "method": "close_button"}

    # No Close button exposed: select the exact tab, verify that it is now selected, and only
    # then send Ctrl+W. Never press Ctrl+W unless the selection is confirmed.
    try:
        tab.Click(simulateMove=False)
    except Exception as exc:
        raise BridgeError(
            f'Chrome would not select the tab "{short}", so I did not press Ctrl+W ({exc.__class__.__name__}).',
            500,
        ) from exc
    if _tab_is_selected(tab) is not True:
        raise BridgeError(
            f'I found the tab "{short}" but could not confirm it was selected, so I did not press Ctrl+W.',
            500,
        )
    _press_keys("ctrl+w")
    return {"ok": True, "message": f'Closed the tab "{short}".', "tab": title, "method": "ctrl+w"}


# --------------------------------------------------------------------------- window focus and search
def _win32_user32() -> Any:
    """user32 with 64-bit-safe HWND signatures for window management calls."""
    import ctypes
    from ctypes import wintypes

    user32 = _user32()
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    return user32


def _window_handle(control: Any) -> int:
    try:
        return int(getattr(control, "NativeWindowHandle", 0) or 0)
    except Exception:
        return 0


def _window_is_visible(control: Any) -> bool:
    """True for a shown top-level window (a minimised window still counts as visible)."""
    handle = _window_handle(control)
    if handle:
        try:
            return bool(_win32_user32().IsWindowVisible(handle))
        except Exception:
            pass
    try:
        return not bool(control.IsOffscreen)
    except Exception:
        return True


def _focused_window_title() -> str:
    """Title of the current foreground window, or "" when it cannot be read."""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes

        user32 = _win32_user32()
        handle = user32.GetForegroundWindow()
        if not handle:
            return ""
        length = user32.GetWindowTextLengthW(handle)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(handle, buffer, length + 1)
        return " ".join(buffer.value.split())
    except Exception:
        return ""


def _bring_to_foreground(window: Any) -> bool:
    """Bring a top-level window to the foreground, restoring it if it is minimised."""
    handle = _window_handle(window)
    user32 = None
    if handle:
        try:
            user32 = _win32_user32()
            if user32.IsIconic(handle):
                user32.ShowWindow(handle, 9)  # SW_RESTORE
            elif not user32.IsWindowVisible(handle):
                user32.ShowWindow(handle, 5)  # SW_SHOW
        except Exception:
            user32 = None
    set_active = getattr(window, "SetActive", None)
    if callable(set_active):
        try:
            if set_active(0):
                return True
        except Exception:
            pass
    if user32 is None or not handle:
        return False
    try:
        if user32.SetForegroundWindow(handle):
            return True
        # Windows refuses SetForegroundWindow for a background process. Attach briefly to the
        # foreground and target input queues, bring the window to the top, then detach again.
        import ctypes

        current = ctypes.windll.kernel32.GetCurrentThreadId()
        threads = {user32.GetWindowThreadProcessId(handle, None)}
        foreground = user32.GetForegroundWindow()
        if foreground:
            threads.add(user32.GetWindowThreadProcessId(foreground, None))
        attached: list[int] = []
        for thread in threads:
            if thread and thread != current and user32.AttachThreadInput(current, thread, True):
                attached.append(thread)
        try:
            user32.BringWindowToTop(handle)
            user32.SetForegroundWindow(handle)
            return bool(user32.GetForegroundWindow() == handle)
        finally:
            for thread in attached:
                user32.AttachThreadInput(current, thread, False)
    except Exception:
        return False


def _window_not_found_message(target: str, titles: Any) -> str:
    keyword = _short_tab_title(target, 40)
    if not list(titles):
        return f'No visible window matches "{keyword}", so I did not type anything.'
    listing = _format_tab_list(titles)
    return (
        f'No visible window matches "{keyword}", so I did not type anything. '
        f"Visible windows: {listing}" + ("" if listing.endswith(".") else ".")
    )


def _focus_window(target: str) -> str:
    """Focus the first visible window whose title contains `target` (case-insensitive).

    Returns the matched window's full title. Read-only until a match is found; raises
    BridgeError(404) listing the visible windows when nothing matches.
    """
    _require_windows("Focusing another window")
    keyword = " ".join(str(target or "").split())
    if not keyword:
        raise BridgeError('Tell me which window to focus, for example "chrome".')
    auto = _uiautomation()
    root = auto.GetRootControl()
    needle = keyword.casefold()
    titles: list[str] = []
    for control in _control_children(root):
        if _control_type(control) != "WindowControl":
            continue
        title = _control_name(control)
        if not title or title in titles or not _window_is_visible(control):
            continue
        titles.append(title)
        if needle in title.casefold():
            if not _bring_to_foreground(control):
                raise BridgeError(
                    f'Found the window "{_short_tab_title(title)}" but Windows would not bring it to the front.',
                    500,
                )
            return title
    raise BridgeError(_window_not_found_message(keyword, titles), 404)


def _open_url_in_chrome(url: str) -> None:
    """Open `url` in Google Chrome (starting Chrome or a new tab as needed), else the default browser."""
    safe_url = validate_url(url)
    try:
        command = _resolve_app_command("chrome")
    except BridgeError:
        # Chrome is not installed here; the default browser still opens the search results.
        _open_url(safe_url)
        return
    _run_detached([*command, safe_url])


def search_youtube(query: Any) -> dict:
    """Open YouTube search results for `query` directly, without typing into a search box."""
    cleaned = normalize_search_query(query)
    url = YOUTUBE_SEARCH_URL + quote_plus(cleaned)
    _open_url_in_chrome(url)
    return {
        "ok": True,
        "message": f'Searched YouTube for "{cleaned}".',
        "query": cleaned,
        "url": url,
    }


def _battery_status() -> dict | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _SYSTEM_POWER_STATUS(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", wintypes.BYTE),
                ("BatteryFlag", wintypes.BYTE),
                ("BatteryLifePercent", wintypes.BYTE),
                ("SystemStatusFlag", wintypes.BYTE),
                ("BatteryLifeTime", wintypes.DWORD),
                ("BatteryFullLifeTime", wintypes.DWORD),
            ]

        status = _SYSTEM_POWER_STATUS()
        if not ctypes.WinDLL("kernel32", use_last_error=True).GetSystemPowerStatus(ctypes.byref(status)):
            return None
        percent = int(status.BatteryLifePercent)
        flag = int(status.BatteryFlag)
        plugged_in = {0: False, 1: True}.get(int(status.ACLineStatus))
        if flag == 255:
            charging: bool | None = None
        elif flag & 128:
            charging = False
        else:
            charging = bool(flag & 8)
        return {
            "percent": None if percent == 255 else percent,
            "plugged_in": plugged_in,
            "charging": charging,
        }
    except Exception:
        return None


def _memory_status() -> dict | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        total = int(status.ullTotalPhys)
        available = int(status.ullAvailPhys)
        if total <= 0:
            return None
        return {
            "percent_used": int(status.dwMemoryLoad),
            "total_mb": round(total / (1024 * 1024)),
            "available_mb": round(available / (1024 * 1024)),
        }
    except Exception:
        return None


def _filetime_to_int(value: Any) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _cpu_percent(sample_seconds: float = 0.12) -> int | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        def sample() -> tuple[int, int, int]:
            idle = _FILETIME()
            kernel = _FILETIME()
            user = _FILETIME()
            if not kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                raise OSError("GetSystemTimes failed")
            return _filetime_to_int(idle), _filetime_to_int(kernel), _filetime_to_int(user)

        idle_a, kernel_a, user_a = sample()
        time.sleep(max(0.0, float(sample_seconds)))
        idle_b, kernel_b, user_b = sample()
        idle_delta = idle_b - idle_a
        total_delta = (kernel_b - kernel_a) + (user_b - user_a)
        if total_delta <= 0:
            return None
        busy = max(0, min(total_delta, total_delta - idle_delta))
        return int(round(100.0 * busy / total_delta))
    except Exception:
        return None


def _clock_status() -> dict:
    now = datetime.now().astimezone()
    return {
        "local_time": now.isoformat(timespec="seconds"),
        "timezone": now.tzname() or time.tzname[0],
    }


def collect_system_status() -> dict:
    """Gather battery, CPU, RAM and local time without any third-party dependency."""
    status: dict[str, Any] = {"platform": sys.platform, **_clock_status()}
    battery = _battery_status()
    if battery is not None:
        status["battery"] = battery
    cpu = _cpu_percent()
    if cpu is not None:
        status["cpu_percent"] = cpu
    memory = _memory_status()
    if memory is not None:
        status["memory"] = memory
    return status


def format_status_message(status: Mapping[str, Any]) -> str:
    """Build one short spoken sentence from collect_system_status() output."""
    parts: list[str] = []
    battery = status.get("battery")
    if isinstance(battery, Mapping):
        percent = battery.get("percent")
        if percent is None:
            parts.append("Battery level unknown")
        else:
            text = f"Battery {percent}%"
            if battery.get("plugged_in") is True:
                text += " (plugged in)"
            elif battery.get("plugged_in") is False:
                text += " (on battery)"
            if battery.get("charging") is True:
                text += ", charging"
            parts.append(text)
    cpu = status.get("cpu_percent")
    if cpu is not None:
        parts.append(f"CPU {cpu}%")
    memory = status.get("memory")
    if isinstance(memory, Mapping) and memory.get("percent_used") is not None:
        parts.append(f"RAM {memory['percent_used']}% used")
    local_time = status.get("local_time")
    if local_time:
        try:
            moment = datetime.fromisoformat(str(local_time))
            clock = moment.strftime("%I:%M %p").lstrip("0")
            parts.append(f"local time {clock}")
        except ValueError:
            parts.append(f"local time {local_time}")
    return "; ".join(parts) + "." if parts else "The laptop status is unavailable."


# --------------------------------------------------------------------------- actions
def _do_open_app(command: dict) -> dict:
    app = command["target"]
    _launch_app(app)
    return {"ok": True, "message": f"Opened {APP_DISPLAY_NAMES[app]}."}


def _do_open_url(command: dict) -> dict:
    _open_url(command["target"])
    return {"ok": True, "message": "Opened the website in the default browser."}


def _do_type_text(command: dict) -> dict:
    text = command["text"]
    target = command.get("target") or ""
    window = ""
    if target:
        # Focus the named window first, then give Windows a moment to hand over the keyboard.
        window = _focus_window(target)
        time.sleep(WINDOW_FOCUS_SETTLE_SECONDS)
    _type_text(text)
    submitted = bool(command.get("submit"))
    if submitted:
        time.sleep(SUBMIT_KEY_DELAY_SECONDS)
        _press_keys("enter")
    typed_window = window or _focused_window_title()
    count = len(text)
    message = f"Typed {count} characters"
    if typed_window:
        message += f' into "{_short_tab_title(typed_window)}"'
    if submitted:
        message += " and pressed Enter"
    result = {"ok": True, "message": message + ".", "characters": count, "submitted": submitted}
    if typed_window:
        result["window"] = typed_window
    return result


def _do_press_keys(command: dict) -> dict:
    _press_keys(command["target"])
    return {"ok": True, "message": f"Pressed {command['target']}."}


def _do_media(command: dict) -> dict:
    media = command["target"]
    _send_media_key(media)
    return {"ok": True, "message": MEDIA_MESSAGES[media]}


def _do_status(command: dict) -> dict:
    return {"ok": True, "message": "Bridge is online and ready."}


def _do_system_status(command: dict) -> dict:
    status = collect_system_status()
    return {"ok": True, "message": format_status_message(status), "system": status}


def _do_lock(command: dict) -> dict:
    _lock_workstation()
    return {"ok": True, "message": "Locked the laptop."}


def _do_close_tab(command: dict) -> dict:
    return close_chrome_tab(command["target"])


def _do_youtube_search(command: dict) -> dict:
    return search_youtube(command["text"])


def _do_hibernate(command: dict) -> dict:
    _hibernate_pc()
    return {"ok": True, "message": "Hibernating the laptop."}


def _do_sleep(command: dict) -> dict:
    _sleep_pc()
    return {"ok": True, "message": "Putting the laptop to sleep."}


ActionHandler = Callable[[dict], dict]
_DEFAULT_HANDLERS: dict[str, ActionHandler] = {
    "open_app": _do_open_app,
    "open_url": _do_open_url,
    "type_text": _do_type_text,
    "press_keys": _do_press_keys,
    "media": _do_media,
    "close_tab": _do_close_tab,
    "youtube_search": _do_youtube_search,
    "status": _do_status,
    "system_status": _do_system_status,
    "lock": _do_lock,
    "hibernate": _do_hibernate,
    "sleep": _do_sleep,
}


def execute_command(
    payload: Any,
    *,
    handlers: Mapping[str, ActionHandler] | None = None,
) -> dict:
    """Validate and run one bridge action, returning the JSON-serialisable response.

    Raises BridgeError for invalid/unsafe commands or failed actions. `handlers` lets tests
    substitute OS-side effects without touching the real desktop.
    """
    command = normalize_command(payload)
    available = _DEFAULT_HANDLERS if handlers is None else handlers
    handler = available.get(command["action"])
    if handler is None:
        raise BridgeError("Unsupported action. The bridge only runs allowlisted laptop commands.")
    result = handler(command)
    response = {"ok": bool(result.get("ok", True)), "action": command["action"]}
    response.update(result)
    return response


# --------------------------------------------------------------------------- HTTP server
def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class BridgeRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler. Authorization is checked before routing for every method and path."""

    protocol_version = "HTTP/1.1"
    server_version = f"JarvisPCBridge/{VERSION}"
    sys_version = ""
    server: "BridgeHTTPServer"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s %s", self.address_string(), fmt % args)

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: Mapping[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)
        self.close_connection = True

    def _require_auth(self, *, head_only: bool = False) -> bool:
        if token_matches(self.headers.get("Authorization"), self.server.token):
            return True
        self._send_json(
            401,
            {"ok": False, "error": "Unauthorized"},
            extra_headers={"WWW-Authenticate": 'Bearer realm="jarvis-pc-bridge"'},
            head_only=head_only,
        )
        return False

    def _path(self) -> str:
        path = urlsplit(self.path).path or "/"
        return path.rstrip("/") or "/"

    def _method_not_allowed(self, *, head_only: bool = False) -> None:
        if not self._require_auth(head_only=head_only):
            return
        self._send_json(
            405,
            {"ok": False, "error": "Method not allowed"},
            extra_headers={"Allow": "GET, POST"},
            head_only=head_only,
        )

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler naming
        if not self._require_auth():
            return
        if self._path() in ("/health", "/status"):
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "jarvis-pc-bridge",
                    "version": VERSION,
                    "message": "Bridge is online and ready.",
                },
            )
            return
        if self._path() in POST_PATHS:
            self._send_json(405, {"ok": False, "error": "Method not allowed"}, extra_headers={"Allow": "POST"})
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_HEAD(self) -> None:  # noqa: N802
        self._method_not_allowed(head_only=True)

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        if self._path() not in POST_PATHS:
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        payload = self._read_json()
        if payload is None:
            return
        try:
            result = self.server.executor(payload)
        except BridgeError as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.message, "message": exc.message})
            return
        except Exception:
            logger.exception("PC bridge action failed unexpectedly")
            message = "The laptop bridge failed to carry out that action."
            self._send_json(500, {"ok": False, "error": message, "message": message})
            return
        if not isinstance(result, dict):
            result = {"ok": True, "message": str(result)}
        status = 200 if result.get("ok", True) else 400
        self._send_json(status, result)

    def _read_json(self) -> dict | None:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._send_json(411, {"ok": False, "error": "Content-Length is required"})
            return None
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
            return None
        if length <= 0:
            self._send_json(400, {"ok": False, "error": "Request body is empty"})
            return None
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "Request body is too large"})
            return None
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._send_json(400, {"ok": False, "error": "Incomplete request body"})
            return None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"ok": False, "error": "Request body must be valid JSON"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "Request body must be a JSON object"})
            return None
        return payload

    def __getattr__(self, name: str) -> Any:
        # BaseHTTPRequestHandler looks up do_<METHOD>; route every unhandled method through the
        # same auth check and a 405 so no verb can bypass Authorization.
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)


class BridgeHTTPServer(ThreadingHTTPServer):
    """Threaded loopback server carrying the expected token and action executor."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler] = BridgeRequestHandler,
        *,
        token: str,
        executor: Callable[[Any], dict] | None = None,
    ) -> None:
        if not token:
            raise BridgeConfigError("A non-empty PC_BRIDGE_TOKEN is required.")
        super().__init__(server_address, RequestHandlerClass)
        self.token = token
        self.executor = executor or execute_command


def port_from_env(env: Mapping[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw = str(source.get(PORT_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError as exc:
        raise BridgeConfigError(f"{PORT_ENV} must be a whole number between 1 and 65535.") from exc
    if not 1 <= port <= 65535:
        raise BridgeConfigError(f"{PORT_ENV} must be a whole number between 1 and 65535.")
    return port


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        token = token_from_env()
        port = port_from_env()
        server = BridgeHTTPServer((DEFAULT_HOST, port), token=token)
    except BridgeConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Could not start the PC bridge on {DEFAULT_HOST}:{port}: {exc}", file=sys.stderr)
        return 1
    if len(token) < 24:
        logger.warning("%s is shorter than 24 characters; use a long random token.", TOKEN_ENV)
    logger.info("JARVIS PC bridge %s listening on http://%s:%d (Bearer token required)", VERSION, DEFAULT_HOST, port)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        logger.info("Stopping the PC bridge.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
