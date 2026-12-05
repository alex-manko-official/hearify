"""Сервис расшифровки: связывает скачивание, движок и форматирование."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from aiogram import Bot

from app import texts
from app.asr.audio import AudioTooLongError, download_voice, probe_duration
from app.asr.engine import PartialFn, Transcriber
from app.config import Settings
from app.services.formatting import fit_escaped, plain
from app.services.limits import RateLimiter
from app.services.media import VoiceTarget, fmt_duration
from app.services.text import segments_to_text
from app.storage.db import Storage

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Result:
    ok: bool
    text: str
    detail: str = ""
    asr_ms: int = 0
    duration: float = 0.0
    segments: list = field(default_factory=list)
    language: str | None = None


class TranscriptionService:
    def __init__(
        self,
        bot: Bot,
        engine: Transcriber,
        storage: Storage,
        limiter: RateLimiter,
        settings: Settings,
    ) -> None:
        self._bot = bot
        self._engine = engine
        self._storage = storage
        self._limiter = limiter
        self._settings = settings

    async def run(
        self,
        target: VoiceTarget,
        *,
        user_id: int,
        chat_id: int | None,
        language: str | None = None,
        on_partial: PartialFn | None = None,
    ) -> Result:
        limit = self._settings.max_voice_seconds
        if target.duration and target.duration > limit:
            await self._log(user_id, chat_id, target.duration, 0, "too_long")
            return Result(
                ok=False,
                text="",
                detail=texts.TOO_LONG_AFTER_DOWNLOAD.format(duration=fmt_duration(target.duration)),
            )

        t0 = time.monotonic()
        path = None
        try:
            path = await asyncio.wait_for(
                download_voice(self._bot, target.file_id, target.suffix), timeout=120
            )
        except AudioTooLongError:
            return Result(
                ok=False,
                text="",
                detail=texts.TOO_LONG_AFTER_DOWNLOAD.format(duration=fmt_duration(limit)),
            )
        except TimeoutError:
            await self._log(user_id, chat_id, target.duration, 0, "download_timeout")
            return Result(ok=False, text="", detail=texts.DETAIL_TIMEOUT)
        except Exception as exc:
            log.warning("download failed: %s", exc)
            await self._log(user_id, chat_id, target.duration, 0, "download_error")
            return Result(ok=False, text="", detail=texts.DETAIL_DOWNLOAD)
        download_ms = int((time.monotonic() - t0) * 1000)

        try:
            duration = target.duration or probe_duration(path)
            if duration > self._settings.max_voice_seconds:
                await self._log(user_id, chat_id, duration, 0, "too_long")
                return Result(
                    ok=False,
                    text="",
                    detail=texts.TOO_LONG_AFTER_DOWNLOAD.format(duration=fmt_duration(duration)),
                )

            async with self._limiter.slot():
                transcript = await self._engine.transcribe(
                    path, duration, language, on_partial=on_partial
                )

            text = segments_to_text(transcript.segments, self._settings.max_message_chars)
            # Экранрованные сущности (&lt; &amp;) длиннее исходных символов,
            # поэтому финальную длину проверяем уже на HTML.
            text = fit_escaped(plain(text), self._settings.max_message_chars)
            await self._log(
                user_id,
                chat_id,
                duration,
                transcript.asr_ms,
                "ok",
                chars=len(text),
            )
            log.info(
                "ok user=%s dur=%.1fs download=%dms asr=%dms total=%dms chars=%d lang=%s(%.2f)",
                user_id,
                duration,
                download_ms,
                transcript.asr_ms,
                int((time.monotonic() - t0) * 1000),
                len(text),
                transcript.language,
                transcript.language_probability,
            )
            return Result(
                ok=True,
                text=text,
                asr_ms=transcript.asr_ms,
                duration=duration,
                segments=transcript.segments,
                language=transcript.language,
            )
        except Exception:
            log.exception("transcription failed")
            await self._log(user_id, chat_id, target.duration, 0, "asr_error")
            return Result(ok=False, text="", detail=texts.DETAIL_ASR)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)

    async def _log(
        self,
        user_id: int,
        chat_id: int | None,
        duration: float,
        asr_ms: int,
        status: str,
        chars: int = 0,
    ) -> None:
        try:
            await self._storage.log_usage(
                user_id=user_id,
                chat_id=chat_id,
                duration=duration,
                asr_ms=asr_ms,
                chars=chars,
                status=status,
                model=self._engine.model_name,
            )
        except Exception:
            log.exception("could not write usage record")
