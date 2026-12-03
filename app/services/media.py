"""Поиск голосового сообщения в апдейте и построение guest-ответа."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Literal

from aiogram.types import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Message,
)

from app import texts

log = logging.getLogger(__name__)

MediaKind = Literal["voice", "audio", "video_note", "video"]


@dataclass(slots=True)
class VoiceTarget:
    file_id: str
    duration: int
    kind: MediaKind
    mime_type: str | None
    file_size: int | None
    source_message_id: int
    suffix: str


def pick_voice(message: Message) -> VoiceTarget | None:
    """Ищем аудио: сначала то, на что сделан reply, потом в самом сообщении."""
    candidates: list[tuple[Message, bool]] = []
    if message.reply_to_message is not None:
        candidates.append((message.reply_to_message, True))
    candidates.append((message, False))

    for src, _ in candidates:
        target = _extract(src)
        if target is not None:
            return target
    return None


def _extract(msg: Message) -> VoiceTarget | None:
    if msg.voice:
        return VoiceTarget(
            file_id=msg.voice.file_id,
            duration=msg.voice.duration,
            kind="voice",
            mime_type=msg.voice.mime_type,
            file_size=msg.voice.file_size,
            source_message_id=msg.message_id,
            suffix=".oga",
        )
    if msg.audio:
        return VoiceTarget(
            file_id=msg.audio.file_id,
            duration=msg.audio.duration,
            kind="audio",
            mime_type=msg.audio.mime_type,
            file_size=msg.audio.file_size,
            source_message_id=msg.message_id,
            suffix=_suffix_for(msg.audio.mime_type, msg.audio.file_name),
        )
    if msg.video_note:
        return VoiceTarget(
            file_id=msg.video_note.file_id,
            duration=msg.video_note.duration,
            kind="video_note",
            mime_type="video/mp4",
            file_size=msg.video_note.file_size,
            source_message_id=msg.message_id,
            suffix=".mp4",
        )
    if msg.video:
        return VoiceTarget(
            file_id=msg.video.file_id,
            duration=msg.video.duration,
            kind="video",
            mime_type=msg.video.mime_type,
            file_size=msg.video.file_size,
            source_message_id=msg.message_id,
            suffix=".mp4",
        )
    # Пересланное/документ с аудио
    if msg.document and (msg.document.mime_type or "").startswith(("audio/", "video/")):
        return VoiceTarget(
            file_id=msg.document.file_id,
            duration=0,
            kind="audio",
            mime_type=msg.document.mime_type,
            file_size=msg.document.file_size,
            source_message_id=msg.message_id,
            suffix=_suffix_for(msg.document.mime_type, msg.document.file_name),
        )
    return None


def _suffix_for(mime: str | None, file_name: str | None) -> str:
    if file_name and "." in file_name:
        return "." + file_name.rsplit(".", 1)[1].lower()
    mapping = {
        "audio/mpeg": ".mp3",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/mp4": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/wav": ".wav",
        "audio/flac": ".flac",
        "video/mp4": ".mp4",
    }
    return mapping.get(mime or "", ".bin")


def article(
    text: str,
    *,
    title: str | None = None,
    description: str | None = None,
    result_id: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> InlineQueryResultArticle:
    """Один InlineQueryResultArticle — единственное, что принимает answerGuestQuery.

    result_id: если передан, повторный вызов с тем же id не создаст дубль.
    """
    return InlineQueryResultArticle(
        id=result_id or f"v2t-{int(time.time() * 1000)}",
        title=title or texts.RESULT_TITLE,
        description=description,
        input_message_content=InputTextMessageContent(
            message_text=text,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        ),
        reply_markup=reply_markup,
    )


def fmt_duration(seconds: float) -> str:
    total = round(seconds)
    minutes, sec = divmod(max(total, 0), 60)
    return f"{minutes}:{sec:02d}"
