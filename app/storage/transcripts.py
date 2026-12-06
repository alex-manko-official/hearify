"""Хранение расшифровок под ключом сообщения.

Зачем: callback-кнопка приходит без текста расшифровки и без file_id исходного
голосового. Чтобы перевести/пересобрать/перераспознать сообщение, нужен
исходный контекст. Он кладётся сюда при отправке ответа.

Ключ (`key`) — один из двух вариантов:
  - `inline_message_id` для guest-сообщений (единственный id, который есть);
  - `m:<chat_id>:<message_id>` для обычных сообщений бота в личке.

TTL: расшифровки живут TRANSCRIPT_TTL_HOURS (по умолчанию 24 ч) и чистятся
при старте и периодически.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass

import aiosqlite

from app.asr.engine import Segment

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS transcripts (
    key           TEXT PRIMARY KEY,
    ts            REAL NOT NULL,
    user_id       INTEGER NOT NULL,
    chat_id       INTEGER,
    file_id       TEXT,
    suffix        TEXT,
    language      TEXT,
    duration      REAL,
    text_html     TEXT NOT NULL,
    segments_json TEXT,
    state         TEXT NOT NULL DEFAULT 'ok'
);
CREATE INDEX IF NOT EXISTS idx_transcripts_ts ON transcripts(ts);
CREATE INDEX IF NOT EXISTS idx_transcripts_user ON transcripts(user_id, ts);
"""

STATE_OK = "ok"
STATE_TIMES = "times"


def message_key(chat_id: int, message_id: int) -> str:
    return f"m:{chat_id}:{message_id}"


@dataclass(slots=True)
class TranscriptRecord:
    key: str
    user_id: int
    chat_id: int | None
    file_id: str | None
    language: str | None
    duration: float
    text_html: str
    segments: list[Segment]
    suffix: str = ".oga"
    state: str = STATE_OK

    def __post_init__(self) -> None:
        # Segment — dataclass, приведём к списку dict для сериализации
        self.segments = [s if isinstance(s, Segment) else Segment(**s) for s in self.segments]


class TranscriptStore:
    def __init__(self, db: aiosqlite.Connection, ttl_hours: int = 24) -> None:
        self._db = db
        self._ttl = ttl_hours * 3600

    async def ensure_schema(self) -> None:
        await self._migrate()
        await self._db.executescript(SCHEMA)
        await self._db.commit()

    async def _migrate(self) -> None:
        """Старая схема (inline_message_id, без suffix) -> новая (key, suffix).

        Данные эфемерные (TTL 24 ч), поэтому миграция — просто переименование
        колонки; при неудаче таблица пересоздаётся.
        """
        cur = await self._db.execute("PRAGMA table_info(transcripts)")
        cols = {row["name"] for row in await cur.fetchall()}
        if not cols:
            return  # таблицы ещё нет
        if "key" not in cols and "inline_message_id" in cols:
            await self._db.execute("ALTER TABLE transcripts RENAME COLUMN inline_message_id TO key")
            log.info("transcripts: колонка inline_message_id переименована в key")
            cols.discard("inline_message_id")
            cols.add("key")
        if "text_html" not in cols and "text_plain" in cols:
            await self._db.execute("ALTER TABLE transcripts RENAME COLUMN text_plain TO text_html")
            log.info("transcripts: колонка text_plain переименована в text_html")
            cols.discard("text_plain")
            cols.add("text_html")
        if "suffix" not in cols:
            await self._db.execute("ALTER TABLE transcripts ADD COLUMN suffix TEXT")
            log.info("transcripts: добавлена колонка suffix")
        await self._db.commit()

    async def save(self, rec: TranscriptRecord) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO transcripts "
            "(key, ts, user_id, chat_id, file_id, suffix, language, duration, "
            " text_html, segments_json, state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rec.key,
                time.time(),
                rec.user_id,
                rec.chat_id,
                rec.file_id,
                rec.suffix,
                rec.language,
                rec.duration,
                rec.text_html,
                json.dumps([asdict(s) for s in rec.segments], ensure_ascii=False),
                rec.state,
            ),
        )
        await self._db.commit()

    async def update_result(
        self,
        key: str,
        *,
        text_html: str,
        segments: list[Segment],
        language: str | None,
    ) -> None:
        """Новый результат перераспознавания для того же сообщения."""
        await self._db.execute(
            "UPDATE transcripts "
            "SET text_html = ?, segments_json = ?, language = ?, ts = ?, state = ? "
            "WHERE key = ?",
            (
                text_html,
                json.dumps([asdict(s) for s in segments], ensure_ascii=False),
                language,
                time.time(),
                STATE_OK,
                key,
            ),
        )
        await self._db.commit()

    async def get(self, key: str) -> TranscriptRecord | None:
        cur = await self._db.execute("SELECT * FROM transcripts WHERE key = ?", (key,))
        row = await cur.fetchone()
        if row is None:
            return None
        if time.time() - row["ts"] > self._ttl:
            return None
        return TranscriptRecord(
            key=row["key"],
            user_id=row["user_id"],
            chat_id=row["chat_id"],
            file_id=row["file_id"],
            suffix=row["suffix"] or ".oga",
            language=row["language"],
            duration=row["duration"] or 0.0,
            text_html=row["text_html"],
            segments=[Segment(**s) for s in json.loads(row["segments_json"] or "[]")],
            state=row["state"],
        )

    async def set_state(self, key: str, state: str) -> None:
        await self._db.execute("UPDATE transcripts SET state = ? WHERE key = ?", (state, key))
        await self._db.commit()

    async def delete(self, key: str) -> int:
        """Forget one transcript. Returns how many rows were removed.

        Used by the Delete button: the message is cleared in the chat, so the
        stored text and file_id must not outlive it.
        """
        cur = await self._db.execute("DELETE FROM transcripts WHERE key = ?", (key,))
        await self._db.commit()
        return cur.rowcount or 0

    async def forget_user(self, user_id: int) -> int:
        cur = await self._db.execute("DELETE FROM transcripts WHERE user_id = ?", (user_id,))
        await self._db.commit()
        return cur.rowcount or 0

    async def prune(self) -> int:
        cutoff = time.time() - self._ttl
        cur = await self._db.execute("DELETE FROM transcripts WHERE ts < ?", (cutoff,))
        await self._db.commit()
        return cur.rowcount or 0

    @property
    def ttl_hours(self) -> int:
        return self._ttl // 3600
