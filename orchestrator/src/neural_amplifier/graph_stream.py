"""Shared, bounded, read-only per-seat graph subscriptions for the console."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

import httpx

from .skill_http import StoreCredentialRefused, StoreRegistry


class _Feed:
    def __init__(self) -> None:
        self.state = "connecting"
        self.reason: str | None = None
        self.last_change: float | None = None
        self.changes: deque[dict[str, Any]] = deque(maxlen=30)
        self.cursor = "0"
        self.sequence = 0
        self.task: asyncio.Task[None] | None = None

    def snapshot(self, seat: int) -> dict[str, Any]:
        return {
            "seat": seat,
            "state": self.state,
            "reason": self.reason,
            "last_change_age_s": (
                round(time.monotonic() - self.last_change, 1)
                if self.last_change is not None
                else None
            ),
            "sequence": self.sequence,
            "changes": list(self.changes),
        }


class GraphFeeds:
    """One upstream per registry identity, regardless of the number of viewers.

    Disconnecting the last viewer cancels its upstream; service shutdown cancels all.
    Slow viewers receive a bounded recent snapshot rather than an unbounded queue.
    """

    def __init__(self, registry: StoreRegistry | None, seats: dict[int, str]) -> None:
        self.registry = registry
        self.seats = seats
        self.feeds: dict[str, _Feed] = {}
        self.viewers: dict[str, int] = {}
        self.changed = asyncio.Event()
        self.heartbeat = 5.0
        self.backoff = 1.0

    async def _run(self, identity: str, feed: _Feed) -> None:
        assert self.registry is not None
        delay = self.backoff
        while True:
            feed.state, feed.reason = "connecting", None
            self.changed.set()
            event, cursor, data = "", "", []
            size = 0
            try:
                async for line in self.registry.change_lines(identity, feed.cursor):
                    if feed.state != "connected":
                        feed.state = "connected"
                        self.changed.set()
                    size += len(line)
                    if size > 1024 * 1024:
                        raise ConnectionError("frame_too_large")
                    if line.startswith(":"):
                        continue
                    if line:
                        key, _, value = line.partition(":")
                        value = value.removeprefix(" ")
                        if key == "event":
                            event = value
                        elif key == "id":
                            cursor = value
                        elif key == "data":
                            data.append(value)
                        continue
                    if event == "error":
                        raise ConnectionError("upstream_stream_error")
                    if data:
                        if event != "quipu.changes" or not cursor.isdecimal():
                            raise ConnectionError("invalid_frame")
                        payload = json.loads("\n".join(data))
                        feed.changes.append({"cursor": cursor, "summary": payload})
                        feed.cursor = cursor
                        feed.sequence += 1
                        feed.last_change = time.monotonic()
                        delay = self.backoff
                        self.changed.set()
                    event, cursor, data, size = "", "", [], 0
                raise ConnectionError("upstream_closed")
            except (httpx.HTTPError, ConnectionError, StoreCredentialRefused, ValueError) as exc:
                feed.state = "error"
                feed.reason = (
                    str(exc)
                    if type(exc) is ConnectionError
                    else "credential_unavailable"
                    if isinstance(exc, StoreCredentialRefused)
                    else "invalid_frame"
                    if isinstance(exc, ValueError)
                    else type(exc).__name__
                )
                self.changed.set()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def close(self) -> None:
        tasks = [f.task for f in self.feeds.values() if f.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stream(self, faction: int | None, limit: int | None = None) -> AsyncIterator[str]:
        seats = {s: p for s, p in self.seats.items() if faction is None or s == faction}
        identities = set(seats.values()) if self.registry is not None else set()
        for identity in identities:
            feed = self.feeds.setdefault(identity, _Feed())
            self.viewers[identity] = self.viewers.get(identity, 0) + 1
            if feed.task is None or feed.task.done() or feed.task.cancelling():
                feed.task = asyncio.create_task(self._run(identity, feed))
        try:
            sent = 0
            while True:
                self.changed.clear()
                rows = [self.feeds[p].snapshot(s) for s, p in seats.items()] if identities else []
                body = {"state": "configured" if identities else "not_configured", "seats": rows}
                yield "event: graph\ndata: " + json.dumps(body) + "\n\n"
                sent += 1
                if limit is not None and sent >= limit:
                    break
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), self.heartbeat)
        finally:
            for identity in identities:
                self.viewers[identity] -= 1
                if not self.viewers[identity]:
                    task = self.feeds[identity].task
                    if task is not None:
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
