"""Сквозной тест handler-логики на FakeEngine, без Telegram и без модели."""

from __future__ import annotations

import pytest
from aiogram.types import Chat, Message, User, Voice
from app.config import Settings
from app.handlers.common import Prepared, Reply, prepare
from app.services.limits import RateLimiter
from app.services.media import pick_voice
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
    assert target.suffix == ".oga"


def test_pick_voice_absent() -> None:
    assert pick_voice(make_voice_message(reply=False)) is None


async def test_no_voice_reply(storage) -> None:
    settings = make_settings()
    limiter = RateLimiter(storage, settings)

    reply = await prepare(
        message=make_voice_message(reply=False),
        bot=StubBot(),  # type: ignore[arg-type]
        limiter=limiter,
        config=settings,
    )
    assert reply.text
    assert "No voice message" in reply.text


def make_bot_reply(*, voice: bool) -> Message:
    """Ответ на сообщение бота: текст расшифровки или его собственное голосовое."""
    chat = Chat(id=1, type="private")
    user = User(id=42, is_bot=False, first_name="Alex")
    bot_user = User(id=1, is_bot=True, first_name="Hearify", username="HearifyBot")
    answered = Message(
        message_id=10,
        date=0,
        chat=chat,
        from_user=bot_user,
        voice=(Voice(file_id="f1", file_unique_id="u1", duration=5) if voice else None),
        text=None if voice else "here is the transcript",
    )
    return Message(
        message_id=11,
        date=0,
        chat=chat,
        from_user=user,
        text="thanks!",
        reply_to_message=answered,
    )


async def test_reply_to_bot_text_is_silent(storage) -> None:
    """A "thanks" under a transcript is not a request: never answer it."""
    settings = make_settings()
    limiter = RateLimiter(storage, settings)

    result = await prepare(
        message=make_bot_reply(voice=False),
        bot=StubBot(),  # type: ignore[arg-type]
        limiter=limiter,
        config=settings,
    )

    assert isinstance(result, Reply)
    assert result.text == ""
    assert "No voice message" not in result.text


async def test_reply_to_bot_voice_still_transcribes(storage) -> None:
    """A reply to the bot's own voice message is a normal job."""
    settings = make_settings()
    limiter = RateLimiter(storage, settings)

    result = await prepare(
        message=make_bot_reply(voice=True),
        bot=StubBot(),  # type: ignore[arg-type]
        limiter=limiter,
        config=settings,
    )

    assert isinstance(result, Prepared)
    assert result.target.file_id == "f1"


async def test_reply_to_a_human_text_still_explains(storage) -> None:
    """Only the bot's own messages are ignored; a human's text still gets help."""
    settings = make_settings()
    limiter = RateLimiter(storage, settings)
    answer = Message(
        message_id=10,
        date=0,
        chat=Chat(id=1, type="private"),
        from_user=User(id=7, is_bot=False, first_name="Friend"),
        text="look at this",
    )
    message = Message(
        message_id=11,
        date=0,
        chat=Chat(id=1, type="private"),
        from_user=User(id=42, is_bot=False, first_name="Alex"),
        text="",
        reply_to_message=answer,
    )

    result = await prepare(
        message=message,
        bot=StubBot(),  # type: ignore[arg-type]
        limiter=limiter,
        config=settings,
    )

    assert isinstance(result, Reply)
    assert "No voice message" in result.text


class SilentBot:
    """Bot, который падает, если handler попробует что-то отправить."""

    def __init__(self) -> None:
        self.sent: list = []

    async def me(self):
        return User(id=1, is_bot=True, first_name="Hearify", username="HearifyBot")

    async def __call__(self, method, request_timeout=None):
        self.sent.append(type(method).__name__)
        return type("R", (), {"message_id": 1, "date": 0, "chat": Chat(id=1, type="private")})()


async def test_private_handler_stays_silent_on_a_bot_reply(storage) -> None:
    from app.handlers.guest import build_router

    router = build_router()
    handler = next(
        h for h in router.message.handlers if getattr(h.callback, "__name__", "") == "on_private"
    )

    class NoService:
        async def run(self, *a, **kw):
            raise AssertionError("a reply to the bot must not start a transcription")

    bot = SilentBot()
    message = make_bot_reply(voice=False).as_(bot)  # type: ignore[arg-type]
    await handler.callback(
        message,
        bot,
        NoService(),
        RateLimiter(storage, make_settings()),
        make_settings(),
        storage,
    )

    assert bot.sent == []


async def test_too_long_rejected_early(storage) -> None:
    settings = make_settings(MAX_VOICE_SECONDS=3)
    limiter = RateLimiter(storage, settings)

    reply = await prepare(
        message=make_voice_message(reply=True),  # duration=5
        bot=StubBot(),  # type: ignore[arg-type]
        limiter=limiter,
        config=settings,
    )
    assert reply.is_error
    assert "too long" in reply.text
    assert "0:05" in reply.text


async def test_whitelist_blocks(storage) -> None:
    settings = make_settings(ALLOWED_USER_IDS="999")
    limiter = RateLimiter(storage, settings)

    reply = await prepare(
        message=make_voice_message(reply=True),
        bot=StubBot(),  # type: ignore[arg-type]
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
