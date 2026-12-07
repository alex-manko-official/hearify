"""Shared logic: pre-flight checks and the ASR run.

Deliberately split: the guest reply needs two phases (placeholder immediately,
then editMessageText), so checks are separate from transcription.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from aiogram import Bot

from app import texts
from app.asr.engine import PartialFn
from app.config import Settings
from app.services.limits import RateLimiter
from app.services.media import VoiceTarget, fmt_duration, pick_voice
from app.services.transcribe import TranscriptionService

log = logging.getLogger(__name__)


class Reply:
    """Ready-to-send reply text."""

    __slots__ = ("is_error", "text")

    def __init__(self, text: str, is_error: bool = False) -> None:
        self.text = text
        self.is_error = is_error


@dataclass(slots=True)
class Prepared:
    """Everything checked, transcription may start."""

    target: VoiceTarget
    user_id: int
    chat_id: int | None


class RunResult:
    """Reply text plus everything the button layer needs to remember."""

    __slots__ = ("detail", "is_error", "language", "segments", "text")

    def __init__(
        self,
        text: str,
        segments: list | None = None,
        detail: str = "",
        is_error: bool = False,
        language: str | None = None,
    ) -> None:
        self.text = text
        self.segments = segments or []
        self.detail = detail
        self.is_error = is_error
        self.language = language


async def bot_username(bot: Bot) -> str:
    # In aiogram 3.34 bot.me() is a COROUTINE (BotFullInfo), not a property.
    me = await bot.me()
    return me.username or "bot"


async def is_bot_reply(message, bot: Bot) -> bool:
    """True when the message answers a message the bot itself sent.

    Replying to a transcript to say "thanks" is not a request to transcribe;
    answering that with "No voice message found" is noise, so the callers stay
    silent — but only after `pick_voice` found no audio, so a voice message sent
    as a reply still transcribes. `bot.me()` is cached, no extra round trip.
    """
    answered = message.reply_to_message
    if answered is None or answered.from_user is None:
        return False
    if not answered.from_user.is_bot:
        return False
    me = await bot.me()
    return answered.from_user.id == me.id


async def prepare(
    *,
    message,
    bot: Bot,
    limiter: RateLimiter,
    config: Settings,
) -> Reply | Prepared:
    """Fast checks. Returns either a ready refusal or a job for the ASR."""
    user_id = message.from_user.id if message.from_user else 0

    if not config.is_allowed(user_id):
        log.info("whitelist rejected: user=%s", user_id)
        return Reply(texts.NOT_ALLOWED_SILENT, is_error=True)

    target = pick_voice(message)
    if target is None:
        # A reply to the bot's own text ("thanks") is not a request: stay silent.
        # A reply that does carry audio was caught above and transcribes as usual.
        if await is_bot_reply(message, bot):
            log.info("ignoring a reply to the bot: user=%s", user_id)
            return Reply(texts.NOT_ALLOWED_SILENT, is_error=True)
        username = await bot_username(bot)
        return Reply(texts.NO_VOICE.format(username=username), is_error=True)

    if target.duration and target.duration > config.max_voice_seconds:
        return Reply(
            texts.TOO_LONG.format(
                duration=fmt_duration(target.duration),
                limit=fmt_duration(config.max_voice_seconds),
            ),
            is_error=True,
        )

    ok, reason = await limiter.acquire(user_id)
    if not ok:
        suffix = f" ({reason})" if reason else ""
        return Reply(texts.TOO_FREQUENT.format(suffix=suffix), is_error=True)

    return Prepared(target=target, user_id=user_id, chat_id=message.chat.id)


async def run(
    prepared: Prepared,
    *,
    service: TranscriptionService,
    language: str | None = None,
    on_partial: PartialFn | None = None,
) -> RunResult:
    result = await service.run(
        prepared.target,
        user_id=prepared.user_id,
        chat_id=prepared.chat_id,
        language=language,
        on_partial=on_partial,
    )
    if result.ok:
        # Transcript is arbitrary speech: already escaped by the service.
        return RunResult(
            result.text if result.text else texts.NO_SPEECH,
            segments=result.segments,
            language=result.language,
        )
    return RunResult(texts.FAILED_GENERIC, detail=result.detail, is_error=True)
