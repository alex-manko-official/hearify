"""Хранилище: usage log и состояние rate limit. SQLite через aiosqlite."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import aiosqlite

from app.storage.transcripts import TranscriptStore

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user_id INTEGER NOT NULL,
    chat_id INTEGER,
    duration REAL NOT NULL,
    asr_ms INTEGER NOT NULL DEFAULT 0,
    chars INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    model TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_user_ts ON usage(user_id, ts);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage(ts);

-- LLM actions are counted separately from transcriptions: the daily limits differ.
CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_user_ts ON llm_usage(user_id, ts);

-- The dedup table was never used and is gone from the code. DROP is idempotent
-- and clears the copy that older databases already carry.
DROP TABLE IF EXISTS seen;
"""


class Storage:
    def __init__(self, path: Path, ttl_hours: int = 24) -> None:
        self._path = path
        self._db: aiosqlite.Connection | None = None
        self._ttl_hours = ttl_hours
        self.transcripts: TranscriptStore | None = None

    async def open(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._db.commit()
        self.transcripts = TranscriptStore(self._db, ttl_hours=self._ttl_hours)
        await self.transcripts.ensure_schema()
        log.info("БД открыта: %s", self._path)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None, "Storage.open() не вызван"
        return self._db

    # --- лимиты ---
    async def count_since(self, user_id: int, since_ts: float) -> int:
        cur = await self.db.execute(
            "SELECT COUNT(*) AS n FROM usage WHERE user_id = ? AND ts >= ? AND status = 'ok'",
            (user_id, since_ts),
        )
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def log_usage(
        self,
        *,
        user_id: int,
        chat_id: int | None,
        duration: float,
        asr_ms: int,
        chars: int,
        status: str,
        model: str,
    ) -> None:
        await self.db.execute(
            "INSERT INTO usage (ts, user_id, chat_id, duration, asr_ms, chars, status, model) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), user_id, chat_id, duration, asr_ms, chars, status, model),
        )
        await self.db.commit()

    async def stats(self, hours: int = 24) -> dict[str, int]:
        since = time.time() - hours * 3600
        cur = await self.db.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END), 0) AS ok, "
            "COUNT(DISTINCT user_id) AS users, "
            "COALESCE(SUM(duration), 0) AS seconds "
            "FROM usage WHERE ts >= ?",
            (since,),
        )
        row = await cur.fetchone()
        return dict(row) if row else {}

    # --- LLM quota ---
    async def count_llm_since(self, user_id: int, since_ts: float) -> int:
        """Actions counted against the quota, reservations included.

        A reservation (`ok=0`, written by `acquire_llm` before generation) must
        count, otherwise two presses in the same second both see the same old
        total and both pass. `record_llm(ok=True)` keeps the row and flips it to
        `ok=1`; `record_llm(ok=False)` deletes it, so a failure costs nothing.
        A reservation left behind by a crash ages out with the window.
        """
        cur = await self.db.execute(
            "SELECT COUNT(*) AS n FROM llm_usage WHERE user_id = ? AND ts >= ?",
            (user_id, since_ts),
        )
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def log_llm(self, *, user_id: int, action: str, ok: bool = True) -> None:
        await self.db.execute(
            "INSERT INTO llm_usage (ts, user_id, action, ok) VALUES (?, ?, ?, ?)",
            (time.time(), user_id, action, 1 if ok else 0),
        )
        await self.db.commit()

    async def complete_llm(self, *, user_id: int, action: str) -> None:
        """Turn the oldest pending reservation into a counted action.

        `acquire_llm` reserves by inserting ok=0; a success flips the row to
        ok=1. The oldest row is chosen so the reservation and its settlement
        pair up in order even if several run at once. Admins reserve nothing,
        so a missing reservation falls through to a plain insert: their usage
        is still worth recording.
        """
        cur = await self.db.execute(
            "UPDATE llm_usage SET ok = 1, ts = ? "
            "WHERE id = (SELECT id FROM llm_usage "
            "            WHERE user_id = ? AND action = ? AND ok = 0 "
            "            ORDER BY id LIMIT 1)",
            (time.time(), user_id, action),
        )
        if not cur.rowcount:
            await self.db.execute(
                "INSERT INTO llm_usage (ts, user_id, action, ok) VALUES (?, ?, ?, 1)",
                (time.time(), user_id, action),
            )
        await self.db.commit()

    async def release_llm(self, *, user_id: int, action: str) -> None:
        """Drop the oldest pending reservation: the action failed, no quota spent."""
        await self.db.execute(
            "DELETE FROM llm_usage WHERE id = (SELECT id FROM llm_usage "
            "                                WHERE user_id = ? AND action = ? AND ok = 0 "
            "                                ORDER BY id LIMIT 1)",
            (user_id, action),
        )
        await self.db.commit()

    async def clear_pending_llm(self) -> int:
        """Forget every unsettled reservation. Only safe at startup.

        A pending row means "this action is generating right now". Nothing can
        be generating before the bot starts polling, so every row left over was
        orphaned by a crash or restart and would otherwise eat someone's quota
        until it aged out of the 24 h window.
        """
        cur = await self.db.execute("DELETE FROM llm_usage WHERE ok = 0")
        await self.db.commit()
        return cur.rowcount or 0
