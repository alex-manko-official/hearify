"""Движок распознавания речи.

Протокол + две реализации:
  - WhisperEngine: настоящий faster-whisper. Модель грузится один раз.
  - FakeEngine: для тестов, без модели и без 1.6 ГБ загрузок.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

# Called with the segments decoded so far, from the event loop.
PartialFn = Callable[[list["Segment"]], Awaitable[None]]


@dataclass(slots=True)
class Segment:
    start: float
    end: float
    text: str


@dataclass(slots=True)
class Transcript:
    text: str
    language: str | None
    language_probability: float
    duration: float
    asr_ms: int
    segments: list[Segment]


class Transcriber(Protocol):
    async def transcribe(
        self,
        audio_path: Path,
        duration: float,
        language: str | None = None,
        *,
        on_partial: PartialFn | None = None,
    ) -> Transcript: ...

    @property
    def model_name(self) -> str: ...

    async def warmup(self) -> None: ...


class WhisperEngine:
    """faster-whisper. Блокирующий C++ код выносим в thread.

    WhisperModel не потокобезопасен для параллельных вызовов transcribe(),
    поэтому внутри держим один asyncio.Lock: расшифровки идут строго по одной.
    RATE_GLOBAL_CONCURRENCY ограничивает число задач в очереди, а не параллелизм.
    """

    def __init__(
        self,
        model_name: str,
        device: str,
        compute_type: str,
        download_root: Path,
        beam_size: int = 1,
    ) -> None:
        from faster_whisper import WhisperModel

        self._name = model_name
        self._beam_size = beam_size
        self._lock = asyncio.Lock()
        download_root.mkdir(parents=True, exist_ok=True)
        log.info(
            "загружаю модель %s (device=%s, compute_type=%s)",
            model_name,
            device,
            compute_type,
        )
        t0 = time.monotonic()
        self._model = WhisperModel(
            model_name,
            device=device,
            compute_type=compute_type,
            download_root=str(download_root),
            num_workers=1,
        )
        log.info("модель загружена за %.1f с", time.monotonic() - t0)

    @property
    def model_name(self) -> str:
        return self._name

    async def warmup(self) -> None:
        """Прогрев: первый вызов компилирует ядра и грузит веса в VRAM."""
        t0 = time.monotonic()
        try:
            async with self._lock:
                await asyncio.to_thread(self._transcribe_sync, _WARMUP_AUDIO, 1)
        except Exception as exc:
            log.warning("прогрев не удался: %s", exc)
        else:
            log.info("прогрев модели: %.1f с", time.monotonic() - t0)

    async def transcribe(
        self,
        audio_path: Path,
        duration: float,
        language: str | None = None,
        *,
        on_partial: PartialFn | None = None,
    ) -> Transcript:
        loop = asyncio.get_running_loop() if on_partial is not None else None
        async with self._lock:
            return await asyncio.to_thread(
                self._transcribe_sync, audio_path, duration, language, on_partial, loop
            )

    def _transcribe_sync(
        self,
        audio_path: Path,
        duration: float,
        language: str | None = None,
        on_partial: PartialFn | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> Transcript:
        from app.config import settings

        # None -> configured default; "auto" -> force auto-detect; else fixed code.
        if language == "auto":
            lang: str | None = None
        elif language:
            lang = language
        else:
            lang = settings.language

        t0 = time.monotonic()
        segments_iter, info = self._model.transcribe(
            str(audio_path),
            beam_size=self._beam_size,
            language=lang,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
        )
        segments: list[Segment] = []
        for s in segments_iter:
            if not s.text.strip():
                continue
            segments.append(Segment(start=s.start, end=s.end, text=s.text))
            # faster-whisper decodes lazily: this loop only advances when the
            # generator is pulled, so each segment really is fresh output. Hand
            # it to the loop for a live edit without blocking the decoder.
            if on_partial is not None and loop is not None:
                future = asyncio.run_coroutine_threadsafe(on_partial(list(segments)), loop)
                # Never wait long: a stuck edit must not stall recognition.
                with contextlib.suppress(Exception):
                    future.result(timeout=5)
        text = " ".join(s.text.strip() for s in segments)
        return Transcript(
            text=text,
            language=info.language,
            language_probability=info.language_probability,
            duration=duration,
            asr_ms=int((time.monotonic() - t0) * 1000),
            segments=segments,
        )


class FakeEngine:
    """Заглушка для тестов: эхо-расшифровка заданной длительности."""

    def __init__(
        self, text: str = "тестовая расшифровка", delay: float = 0.0, partials: int = 0
    ) -> None:
        self._text = text
        self._delay = delay
        self._partials = partials
        self.partial_calls = 0

    @property
    def model_name(self) -> str:
        return "fake"

    async def warmup(self) -> None:
        return None

    async def transcribe(
        self,
        audio_path: Path,
        duration: float,
        language: str | None = None,
        *,
        on_partial: PartialFn | None = None,
    ) -> Transcript:
        segments = [Segment(start=0.0, end=duration, text=self._text)]
        # Emit growing prefixes the way the real decoder does, so handler tests
        # exercise the live-text path instead of only the final write.
        if on_partial is not None and self._partials > 0:
            words = self._text.split()
            for step in range(1, self._partials + 1):
                cut = max(1, len(words) * step // self._partials)
                await on_partial([Segment(start=0.0, end=duration, text=" ".join(words[:cut]))])
                self.partial_calls += 1
                if self._delay:
                    await asyncio.sleep(self._delay / self._partials)
        elif self._delay:
            await asyncio.sleep(self._delay)
        return Transcript(
            text=self._text,
            language="ru" if language != "en" else "en",
            language_probability=0.99,
            duration=duration,
            asr_ms=int(self._delay * 1000),
            segments=segments,
        )


def build_engine() -> Transcriber:
    from app.config import settings

    return WhisperEngine(
        model_name=settings.asr_model,
        device=settings.asr_device,
        compute_type=settings.asr_compute_type,
        download_root=settings.models_dir,
        beam_size=settings.asr_beam_size,
    )


# 1 секунда тишины в формате WAV 16 kHz mono, нужна только для прогрева.
def _build_warmup_audio() -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)
    return buf.getvalue()


_WARMUP_AUDIO: Path = None  # type: ignore[assignment]


def warmup_audio_path() -> Path:
    """The silent second used for warm-up, also reused by the GPU keep-alive."""
    return _WARMUP_AUDIO


def init_warmup_audio(tmp_dir: Path) -> None:
    global _WARMUP_AUDIO
    tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_dir / "_warmup.wav"
    path.write_bytes(_build_warmup_audio())
    _WARMUP_AUDIO = path
