"""Сквозной тест handler-логики на FakeEngine, без Telegram и без модели."""

from __future__ import annotations

import pytest
from aiogram.types import Chat, Message, User, Voice
from app.asr.engine import FakeEngine
from app.config import Settings
from app.handlers.common import process
from app.services.limits import RateLimiter
from app.services.media import pick_voice
from app.services.transcribe import TranscriptionService
from app.storage.db import Storage


@pytest.fixture
async def storage(tmp_path):
    st = Storage(tmp_path / "t.db")
    await st.open()
    yield st
    await st.close()


def make_settings(**kw) -> Settings:
    base = {"BOT_TOKEN": "1:x", "RATE_PER_USER_MINUTE": 10, "RATE_PER_USER_HOUR": 50}
    base.update(kw)
    return Settings(**base)


def make_voice_message(*, reply: bool = True) -> Message:
    chat = Chat(id=1, type="private")
    user = User(id=42, is_bot=False, first_name="Alex")
    voice = Voice(file_id="f1", file_unique_id="u1", duration=5)
    rt = (
        Message(
            message_id=10,
            date=0,
            chat=chat,
            from_user=user,
            voice=voice,
        )
        if reply
        else None
    )
    return Message(
        message_id=11,
        date=0,
        chat=chat,
        from_user=user,
        text="",
        reply_to_message=rt,
    )


class StubBot:
    """Минимальный бот: только то, что нужно handler-логике."""

    def __init__(self) -> None:
        self.me_obj = User(id=1, is_bot=True, first_name="Hearify", username="HearifyBot")

    async def me(self):
        return self.me_obj

    async def get_file(self, file_id):
        raise AssertionError("в этом тесте не должно скачиваться")

    async def download_file(self, *a, **kw):
        raise AssertionError("в этом тесте не должно скачиваться")


def test_pick_voice_from_reply() -> None:
    target = pick_voice(make_voice_message(reply=True))
    assert target is not None
    assert target.file_id == "f1"
    assert target.duration == 5
    assert target.kind == "voice"


def test_pick_voice_absent() -> None:
    assert pick_voice(make_voice_message(reply=False)) is None


async def test_no_voice_reply(storage) -> None:
    engine = FakeEngine()
    settings = make_settings()
    limiter = RateLimiter(storage, settings)
    service = TranscriptionService(StubBot(), engine, storage, limiter, settings)  # type: ignore[arg-type]

    reply = await process(
        message=make_voice_message(reply=False),
        bot=StubBot(),  # type: ignore[arg-type]
        service=service,
        limiter=limiter,
        config=settings,
    )
    assert reply.is_error
    assert "No voice message" in reply.text


async def test_too_long_rejected_early(storage) -> None:
    engine = FakeEngine()
    settings = make_settings(MAX_VOICE_SECONDS=3)
    limiter = RateLimiter(storage, settings)
    service = TranscriptionService(StubBot(), engine, storage, limiter, settings)  # type: ignore[arg-type]

    reply = await process(
        message=make_voice_message(reply=True),  # duration=5
        bot=StubBot(),  # type: ignore[arg-type]
        service=service,
        limiter=limiter,
        config=settings,
    )
    assert reply.is_error
    assert "too long" in reply.text
    assert "0:05" in reply.text


async def test_whitelist_blocks(storage) -> None:
    engine = FakeEngine()
    settings = make_settings(ALLOWED_USER_IDS="999")
    limiter = RateLimiter(storage, settings)
    service = TranscriptionService(StubBot(), engine, storage, limiter, settings)  # type: ignore[arg-type]

    reply = await process(
        message=make_voice_message(reply=True),
        bot=StubBot(),  # type: ignore[arg-type]
        service=service,
        limiter=limiter,
        config=settings,
    )
    assert reply.text == ""


async def test_no_daily_cap_on_transcription(storage) -> None:
    """A heavy user is still allowed: only the per-minute/hour burst applies.

    This is the handler path, not the limiter class: it proves `prepare` no longer
    consults a daily counter, which is what the free-tier cap used to do.
    """
    from app.handlers.common import Prepared, prepare

    settings = make_settings(RATE_PER_USER_MINUTE=100, RATE_PER_USER_HOUR=10_000)
    limiter = RateLimiter(storage, settings)

    for _ in range(30):
        await storage.log_usage(
            user_id=42, chat_id=1, duration=5, asr_ms=1, chars=10, status="ok", model="m"
        )

    result = await prepare(
        message=make_voice_message(reply=True),
        bot=StubBot(),  # type: ignore[arg-type]
        limiter=limiter,
        config=settings,
    )
    assert isinstance(result, Prepared)
