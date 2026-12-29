"""Server-sent events backed by SQLite, so a reload or a reconnect replays history instead of losing it.

One channel per project. Ids are monotonic within a channel; a client that reconnects sends Last-Event-ID and
receives only what it has not seen. Every payload carries run_id, so `run_id:event_id` identifies a row.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from typing import Any

KEEPALIVE_SECONDS = 15.0
RETRY_MS = 1500
HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


class EventBroker:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS events (channel TEXT NOT NULL, id INTEGER NOT NULL, "
                       "run_id TEXT NOT NULL, type TEXT NOT NULL, ts REAL NOT NULL, data TEXT NOT NULL, "
                       "PRIMARY KEY (channel, id))")
            db.commit()

    def publish(self, channel: str, run_id: str, kind: str, data: dict[str, Any] | None = None) -> int:
        body = json.dumps(data or {}, default=str, separators=(",", ":"))
        with self._lock, closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.execute("BEGIN IMMEDIATE")
            number = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM events WHERE channel=?",
                                (channel,)).fetchone()[0]
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)",
                       (channel, number, run_id, kind, time.time(), body))
            db.commit()
        return number

    def latest(self, channel: str) -> int:
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            return db.execute("SELECT COALESCE(MAX(id), 0) FROM events WHERE channel=?", (channel,)).fetchone()[0]

    def replay(self, channel: str, after: int = 0, limit: int = 5000) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            rows = db.execute("SELECT id, run_id, type, ts, data FROM events WHERE channel=? AND id>? "
                              "ORDER BY id LIMIT ?", (channel, after, limit)).fetchall()
        return [{"id": r[0], "run_id": r[1], "type": r[2], "ts": r[3], "data": json.loads(r[4])} for r in rows]

    @staticmethod
    def frame(event: dict[str, Any]) -> str:
        body = json.dumps({"run_id": event["run_id"], "event_id": event["id"], "type": event["type"],
                           "ts": event["ts"], "data": event["data"]}, separators=(",", ":"))
        return f"id: {event['id']}\nevent: polyfax\ndata: {body}\n\n"

    async def stream(self, channel: str, after: int = 0, *, follow: bool = True,
                     poll: float = 0.2) -> AsyncIterator[str]:
        yield f"retry: {RETRY_MS}\n\n"
        quiet = time.monotonic()
        while True:
            rows = self.replay(channel, after)
            for event in rows:
                after = event["id"]
                yield self.frame(event)
            if rows:
                quiet = time.monotonic()
                continue
            if not follow:
                return
            if time.monotonic() - quiet >= KEEPALIVE_SECONDS:
                quiet = time.monotonic()
                yield ": keepalive\n\n"
            await asyncio.sleep(poll)
