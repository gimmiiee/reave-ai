"""Outbound-only device bridge: phones poll JARVIS for commands instead of being reachable.

The VPS cannot dial a phone behind mobile data, so the phone keeps a long-poll connection open
to GET /device/poll and posts execution results to POST /device/result. Commands live only in
memory and are accepted only while the device has polled recently.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

logger = logging.getLogger("jarvis.devices")

DEFAULT_POLL_WAIT_S = 25.0
MAX_POLL_WAIT_S = 30.0
ONLINE_WINDOW_S = 75.0
DEFAULT_SUBMIT_TIMEOUT_S = 10.0
DEVICE_NAME_CHARS = 32


def normalize_device_name(value: Any) -> str:
    raw = "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum() or ch in "-_")
    return raw[:DEVICE_NAME_CHARS] or "phone"


class DeviceHub:
    """In-memory queues and result futures for outbound-polling devices (e.g. a phone)."""

    def __init__(self, token: str = "", *, online_window_s: float = ONLINE_WINDOW_S) -> None:
        self._token = (token or "").strip()
        self._online_window_s = online_window_s
        self._queues: dict[str, asyncio.Queue] = {}
        self._waiters: dict[str, asyncio.Future] = {}
        self._last_seen: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    @property
    def token(self) -> str:
        return self._token

    def _queue(self, device: str) -> asyncio.Queue:
        queue = self._queues.get(device)
        if queue is None:
            queue = asyncio.Queue()
            self._queues[device] = queue
        return queue

    def _touch(self, device: str) -> None:
        self._last_seen[device] = time.monotonic()

    def is_online(self, device: str = "phone") -> bool:
        last = self._last_seen.get(normalize_device_name(device))
        return last is not None and (time.monotonic() - last) <= self._online_window_s

    def online_devices(self) -> list[str]:
        return sorted(name for name in self._last_seen if self.is_online(name))

    async def poll(self, device: str, wait_s: float = DEFAULT_POLL_WAIT_S) -> dict | None:
        """Long-poll for the next command. Returns None when nothing arrives in time."""
        name = normalize_device_name(device)
        self._touch(name)
        if wait_s <= 0:
            wait_s = DEFAULT_POLL_WAIT_S
        wait_s = min(float(wait_s), MAX_POLL_WAIT_S)
        queue = self._queue(name)
        try:
            command = await asyncio.wait_for(queue.get(), timeout=wait_s)
        except asyncio.TimeoutError:
            self._touch(name)
            return None
        self._touch(name)
        return command

    async def submit(
        self,
        device: str,
        command: dict,
        *,
        timeout_s: float = DEFAULT_SUBMIT_TIMEOUT_S,
        require_online: bool = True,
    ) -> dict:
        """Queue a command and wait briefly for the device to report its result.

        Returns {"ok": bool, ...}: offline=True when the device has not polled recently,
        timeout=True when it was online but did not confirm in time.
        """
        name = normalize_device_name(device)
        if require_online and not self.is_online(name):
            return {"ok": False, "offline": True, "error": "The device is not connected."}
        command_id = uuid.uuid4().hex[:12]
        payload = dict(command)
        payload["id"] = command_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiters[command_id] = future
        await self._queue(name).put(payload)
        try:
            result = await asyncio.wait_for(future, timeout=timeout_s)
            if not isinstance(result, dict):
                return {"ok": False, "error": "The device returned an unexpected answer."}
            return result
        except asyncio.TimeoutError:
            return {"ok": False, "timeout": True, "error": "The device did not confirm in time."}
        finally:
            self._waiters.pop(command_id, None)

    def report(self, command_id: str, ok: bool, detail: str = "") -> bool:
        """Deliver a device's execution result to the waiting tool call."""
        waiters = self._waiters
        key = str(command_id or "")
        future = waiters.get(key)
        if future is None or future.done():
            return False
        future.set_result({"ok": bool(ok), "detail": str(detail or "")[:300]})
        return True
