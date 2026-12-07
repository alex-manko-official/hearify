"""Handlers: guest mode in any chat + private chat with the bot.

Dependencies (service, limiter, config, storage) are put into the Dispatcher as
workflow data; aiogram injects them into handler arguments.
"""

from __future__ import annotations

import logging

from aiogram import Bot, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from app import texts
from app.config import Settings
from app.handlers.common import (
    Prepared,
    Reply,
    RunResult,
    bot_username,
    is_bot_reply,
    prepare,
    run,
)
from app.services import animation
from app.services.formatting import escape
from app.services.keyboards import main_keyboard
from app.services.limits import RateLimiter
from app.services.media import article, pick_voice
from app.services.transcribe import TranscriptionService
from app.storage.db import Storage
from app.storage.transcripts import TranscriptRecord, message_key

log = logging.getLogger(__name__)


async def remember(
    storage: Storage,
    key: str,
    *,
    user_id: int,
    chat_id: int | None,
    prepared: Prepared | None,
    result: RunResult,
    language: str | None = None,
) -> None:
    """Сохраняем контекст для кнопок. Ошибка записи не должна ломать ответ."""
    try:
        await storage.transcripts.save(
            TranscriptRecord(
                key=key,
                user_id=user_id,
                chat_id=chat_id,
                file_id=prepared.target.file_id if prepared else None,
                suffix=prepared.target.suffix if prepared else ".oga",
                language=language,
                duration=float(prepared.target.duration or 0) if prepared else 0.0,
                text_html=result.text,
                segments=result.segments,
                state="ok",
            )
        )
    except Exception:
        log.exception("could not persist transcript for buttons")


def _gate(message: Message, config: Settings) -> bool:
    user_id = message.from_user.id if message.from_user else None
    return config.is_allowed(user_id)


def build_router() -> Router:
    router = Router(name="main")

    @router.guest_message()
    async def on_guest(
        message: Message,
        bot: Bot,
        service: TranscriptionService,
        limiter: RateLimiter,
        config: Settings,
        storage: Storage,
    ) -> None:
        log.info(
            "guest_message: chat=%s type=%s user=%s qid=%s voice=%s reply_voice=%s",
            message.chat.id,
            message.chat.type,
            message.from_user.id if message.from_user else None,
            message.guest_query_id,
            bool(message.voice),
            bool(message.reply_to_message and message.reply_to_message.voice),
        )
        early = await prepare(message=message, bot=bot, limiter=limiter, config=config)
        if isinstance(early, Reply):
            if not early.text:
                return  # whitelist rejection: stay silent
            await message.answer_guest_query(result=article(early.text))
            log.info("guest_message: instant reply (%d chars)", len(early.text))
            return

        # Two-phase reply: a placeholder right away so the chat shows the bot
        # picked the voice message up, then the text fills in as it decodes and
        # is replaced by the final version with the keyboard.
        placeholder_text = texts.BUSY
        placeholder = article(
            placeholder_text,
            title=texts.BUSY_TITLE,
            description=texts.RESULT_TITLE,
        )
        try:
            sent = await message.answer_guest_query(result=placeholder)
        except Exception:
            log.exception("guest_message: could not send placeholder")
            sent = None

        inline_id = sent.inline_message_id if sent is not None else None
        edit = None
        if config.live_text and inline_id:

            async def edit(text: str) -> None:
                await bot.edit_message_text(inline_message_id=inline_id, text=text)

        live = animation.LiveText(
            edit,
            limit=config.max_message_chars,
            interval=config.stream_interval,
            start_text=placeholder_text,
        )
        await live.start()
        try:
            result = await run(early, service=service, on_partial=live.push)
        finally:
            await live.stop()

        keyboard = (
            main_keyboard(timestamps_visible=False, gpu_actions=config.gpu_actions)
            if not result.is_error
            else None
        )

        if sent is not None and sent.inline_message_id:
            try:
                await bot.edit_message_text(
                    inline_message_id=inline_id,
                    text=result.text,
                    reply_markup=keyboard,
                )
                await remember(
                    storage,
                    inline_id,
                    user_id=early.user_id,
                    chat_id=early.chat_id,
                    prepared=early,
                    result=result,
                    language=result.language,
                )
                log.info(
                    "guest_message: replaced with transcript (%d chars), keyboard=%s",
                    len(result.text),
                    keyboard is not None,
                )
                return
            except Exception:
                log.exception("guest_message: editMessageText failed, sending a separate reply")

        # The keyboard must come with the fallback too: it was dropped, so a
        # user whose edit failed got a transcript with no buttons at all, even
        # though the record was saved and every action was available.
        fallback = await message.answer_guest_query(
            result=article(result.text, reply_markup=keyboard)
        )
        if fallback.inline_message_id:
            await remember(
                storage,
                fallback.inline_message_id,
                user_id=early.user_id,
                chat_id=early.chat_id,
                prepared=early,
                result=result,
                language=result.language,
            )
        log.info("guest_message: reply sent (%d chars)", len(result.text))

    @router.message(CommandStart())
    async def on_start(message: Message, bot: Bot, config: Settings) -> None:
        if message.chat.type != "private":
            return  # a greeting in someone else's chat is noise
        if not _gate(message, config):
            await message.answer(texts.NOT_ALLOWED_PRIVATE)
            return
        username = await bot_username(bot)
        await message.answer(texts.START_TEXT.format(username=username))

    # /help, /commands, /privacy and /id answer anywhere: in a group the bot only
    # receives commands when it is a member, which is exactly when a reply is
    # wanted. `_gate` still applies, so a whitelist stays a whitelist.
    @router.message(Command("help"))
    async def on_help(message: Message, bot: Bot, config: Settings) -> None:
        if not _gate(message, config):
            if message.chat.type == "private":
                await message.answer(texts.NOT_ALLOWED_PRIVATE)
            return
        username = await bot_username(bot)
        await message.answer(texts.HELP_TEXT.format(username=username))

    @router.message(Command("commands"))
    async def on_commands(message: Message, bot: Bot, config: Settings) -> None:
        if not _gate(message, config):
            if message.chat.type == "private":
                await message.answer(texts.NOT_ALLOWED_PRIVATE)
            return
        username = await bot_username(bot)
        await message.answer(texts.COMMANDS_TEXT.format(username=username))

    @router.message(Command("privacy"))
    async def on_privacy(message: Message, config: Settings) -> None:
        if not _gate(message, config):
            if message.chat.type == "private":
                await message.answer(texts.NOT_ALLOWED_PRIVATE)
            return
        await message.answer(texts.PRIVACY_TEXT.format(ttl=config.transcript_ttl_hours))

    @router.message(Command("id"))
    async def on_id(message: Message, config: Settings) -> None:
        if not _gate(message, config):
            return
        await message.answer(
            texts.CHAT_ID.format(
                chat_id=message.chat.id,
                user_id=message.from_user.id if message.from_user else 0,
            )
        )

    @router.message(Command("stats"))
    async def on_stats(message: Message, config: Settings, storage: Storage) -> None:
        # Metrics are not public: `is_allowed` says nothing about who may read
        # them, and ALLOWED_USER_IDS is empty by default, so it let everyone in.
        user_id = message.from_user.id if message.from_user else None
        if not config.is_admin(user_id):
            if message.chat.type == "private":
                await message.answer(texts.NOT_ALLOWED_PRIVATE)
            return
        stats = await storage.stats(24)
        await message.answer(
            texts.ADMIN_STATS.format(
                total=stats.get("total", 0),
                ok=stats.get("ok", 0),
                users=stats.get("users", 0),
                seconds=stats.get("seconds", 0),
            )
        )

    @router.message(lambda m: m.chat.type == "private")
    async def on_private(
        message: Message,
        bot: Bot,
        service: TranscriptionService,
        limiter: RateLimiter,
        config: Settings,
        storage: Storage,
    ) -> None:
        if not _gate(message, config):
            await message.answer(texts.NOT_ALLOWED_PRIVATE)
            return

        # A reply to the bot's own transcript is a "thanks", not a job: the help
        # text and the "Transcribing…" status would both be noise. Audio replies
        # are checked first, so a voice message sent as a reply still works.
        if pick_voice(message) is None:
            if await is_bot_reply(message, bot):
                return
            username = await bot_username(bot)
            await message.answer(texts.HELP_TEXT.format(username=username))
            return

        status = await message.answer(texts.BUSY)
        try:
            early = await prepare(message=message, bot=bot, limiter=limiter, config=config)
            if isinstance(early, Reply):
                if not early.text:
                    await status.delete()
                    return
                await status.edit_text(early.text)
                return

            live = animation.LiveText(
                status.edit_text if config.live_text else None,
                limit=config.max_message_chars,
                interval=config.stream_interval,
            )
            await live.start()
            try:
                result = await run(early, service=service, on_partial=live.push)
            finally:
                await live.stop()
            keyboard = (
                main_keyboard(timestamps_visible=False, gpu_actions=config.gpu_actions)
                if not result.is_error
                else None
            )
            await status.edit_text(result.text, reply_markup=keyboard)
            if not result.is_error:
                await remember(
                    storage,
                    message_key(message.chat.id, status.message_id),
                    user_id=early.user_id,
                    chat_id=early.chat_id,
                    prepared=early,
                    result=result,
                    language=result.language,
                )
        except Exception as exc:
            log.exception("private handler failed")
            await status.edit_text(texts.ADMIN_UNEXPECTED.format(detail=escape(str(exc))))

    return router
