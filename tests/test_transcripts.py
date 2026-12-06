import asyncio
import time

import pytest
from app.asr.engine import Segment
from app.storage.db import Storage
from app.storage.transcripts import STATE_TIMES, TranscriptRecord


@pytest.fixture
async def storage(tmp_path):
    st = Storage(tmp_path / "t.db")
    await st.open()
    yield st
    await st.close()


def record(key: str = "inline-1", **kw) -> TranscriptRecord:
    base = {
        "key": key,
        "user_id": 42,
        "chat_id": 7,
        "file_id": "file-abc",
        "language": "ru",
        "duration": 12.5,
        "text_html": "привет мир",
        "segments": [Segment(start=0.0, end=12.5, text="привет мир")],
        "state": "ok",
    }
    base.update(kw)
    return TranscriptRecord(**base)


async def test_save_and_get(storage) -> None:
    await storage.transcripts.save(record())
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.text_html == "привет мир"
    assert got.file_id == "file-abc"
    assert got.language == "ru"
    assert len(got.segments) == 1
    assert got.segments[0].text == "привет мир"


async def test_get_missing_returns_none(storage) -> None:
    assert await storage.transcripts.get("nope") is None


async def test_expired_returns_none(storage) -> None:
    # ttl_hours=0 -> всё считается просроченным сразу
    storage.transcripts._ttl = 0
    await storage.transcripts.save(record())
    await asyncio.sleep(0.01)
    assert await storage.transcripts.get("inline-1") is None


async def test_set_state(storage) -> None:
    await storage.transcripts.save(record())
    await storage.transcripts.set_state("inline-1", STATE_TIMES)
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.state == STATE_TIMES


async def test_save_is_idempotent(storage) -> None:
    await storage.transcripts.save(record())
    await storage.transcripts.save(record(text_html="второй раз"))
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.text_html == "второй раз"


async def test_forget_user(storage) -> None:
    await storage.transcripts.save(record("a", user_id=1))
    await storage.transcripts.save(record("b", user_id=1))
    await storage.transcripts.save(record("c", user_id=2))
    deleted = await storage.transcripts.forget_user(1)
    assert deleted == 2
    assert await storage.transcripts.get("a") is None
    assert await storage.transcripts.get("c") is not None


async def test_prune_removes_old(storage) -> None:
    storage.transcripts._ttl = 0
    await storage.transcripts.save(record())
    await asyncio.sleep(0.01)
    removed = await storage.transcripts.prune()
    assert removed == 1


async def test_segments_survive_roundtrip(storage) -> None:
    segs = [
        Segment(start=0.0, end=1.5, text="первый"),
        Segment(start=1.5, end=3.0, text="второй"),
    ]
    await storage.transcripts.save(record(segments=segs))
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert [s.text for s in got.segments] == ["первый", "второй"]
    assert got.segments[1].start == 1.5


async def test_update_result_replaces_text_and_resets_state(storage) -> None:
    await storage.transcripts.save(record(state=STATE_TIMES))
    await storage.transcripts.update_result(
        "inline-1",
        text_html="новый текст",
        segments=[Segment(start=0, end=2, text="новый текст")],
        language="en",
    )
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.text_html == "новый текст"
    assert got.language == "en"
    assert got.state == "ok"
    assert got.file_id == "file-abc"  # исходник остался, можно перезапускать ещё


async def test_message_key_is_distinct_from_inline_id(storage) -> None:
    from app.storage.transcripts import message_key

    assert message_key(1, 2) == "m:1:2"
    await storage.transcripts.save(record(key=message_key(1, 2)))
    assert await storage.transcripts.get(message_key(1, 2)) is not None
    assert await storage.transcripts.get("1") is None


async def test_migration_from_old_schema(tmp_path) -> None:
    """Старая таблица (inline_message_id, text_plain) должна пережить открытие."""
    import aiosqlite

    db_path = tmp_path / "old.db"
    async with aiosqlite.connect(db_path) as db:
        await db.executescript(
            """
            CREATE TABLE transcripts (
                inline_message_id TEXT PRIMARY KEY,
                ts REAL NOT NULL,
                user_id INTEGER NOT NULL,
                chat_id INTEGER,
                file_id TEXT,
                language TEXT,
                duration REAL,
                text_plain TEXT NOT NULL,
                segments_json TEXT,
                state TEXT NOT NULL DEFAULT 'ok'
            );
            """
        )
        await db.execute(
            "INSERT INTO transcripts VALUES ('old-1', ?, 42, 7, 'f', 'ru', 5.0,"
            " 'старый текст', '[]', 'ok')",
            (time.time(),),
        )
        await db.commit()

    st = Storage(db_path)
    await st.open()
    try:
        got = await st.transcripts.get("old-1")
        assert got is not None
        assert got.text_html == "старый текст"
    finally:
        await st.close()


async def test_old_dedup_table_is_dropped(tmp_path) -> None:
    """The `seen` table was never used; an old database still carries it."""
    import aiosqlite

    db_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(db_path) as db:
        await db.executescript(
            "CREATE TABLE seen (query_id TEXT PRIMARY KEY, ts REAL NOT NULL);"
            "INSERT INTO seen VALUES ('q1', 1.0);"
        )
        await db.commit()

    st = Storage(db_path)
    await st.open()
    try:
        cur = await st.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in await cur.fetchall()}
        assert "seen" not in tables
        assert {"transcripts", "usage", "llm_usage"} <= tables
    finally:
        await st.close()
