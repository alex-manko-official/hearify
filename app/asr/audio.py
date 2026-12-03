"""Скачивание аудио из Telegram и определение длительности."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from aiogram import Bot

from app import texts

log = logging.getLogger(__name__)


class AudioTooLongError(Exception):
    def __init__(self, duration: int, limit: int) -> None:
        super().__init__(f"{duration}s > {limit}s")
        self.duration = duration
        self.limit = limit


class AudioUnavailableError(Exception):
    pass


async def download_voice(bot: Bot, file_id: str, suffix: str = ".oga") -> Path:
    """Скачивает файл в временную папку. Вызывающий обязан удалить."""
    try:
        tg_file = await bot.get_file(file_id)
    except Exception as exc:
        raise AudioUnavailableError(f"getFile: {exc}") from exc

    fd, name = tempfile.mkstemp(suffix=suffix, prefix="v2t-")
    path = Path(name)
    try:
        await bot.download_file(tg_file.file_path, destination=path)
    except Exception as exc:
        path.unlink(missing_ok=True)
        raise AudioUnavailableError(f"download: {exc}") from exc
    finally:
        import os

        os.close(fd)

    if not path.exists() or path.stat().st_size == 0:
        path.unlink(missing_ok=True)
        raise AudioUnavailableError(texts.DETAIL_EMPTY_FILE)
    return path


def probe_duration(path: Path) -> float:
    """Длительность через PyAV (ffmpeg внутри пакета av, без внешнего ffmpeg)."""
    import av

    try:
        with av.open(str(path)) as container:
            if container.duration is not None:
                return container.duration / 1_000_000
            audio = next((s for s in container.streams if s.type == "audio"), None)
            if audio is None or audio.duration is None:
                return 0.0
            return float(audio.duration * audio.time_base)
    except Exception as exc:
        log.warning("не смог определить длительность %s: %s", path.name, exc)
        return 0.0
