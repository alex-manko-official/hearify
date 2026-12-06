"""Точка входа: сборка зависимостей, polling, graceful shutdown."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

# Позволяет запускать `python app\main.py` без -m и без PYTHONPATH.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import ErrorEvent, Update

from app.asr.engine import Transcriber, build_engine, init_warmup_audio, warmup_audio_path
from app.commands import register as register_commands
from app.config import ROOT, settings
from app.handlers.callbacks import build_router as build_callbacks_router
from app.handlers.guest import build_router
from app.llm.engine import build_llm
from app.services.limits import RateLimiter
from app.services.transcribe import TranscriptionService
from app.storage.db import Storage
from app.telegram_transport import session_with_fallback

log = logging.getLogger(__name__)

ALLOWED_UPDATES = ["message", "guest_message", "callback_query"]


def setup_logging() -> None:
    """Логи в UTF-8 и в консоль, и в файл.

    Важно: FileHandler с encoding='utf-8' корректно пишет кириллицу, а вот
    StreamHandler в перенаправленный через Start-Process поток на Windows
    использует cp1251 — поэтому консольный поток перенастраиваем явно.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                log.debug("could not reconfigure %s", stream, exc_info=True)
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-22s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(ROOT / "data" / "bot.log", encoding="utf-8"),
        ],
        force=True,
    )
    # py 3.15 / PYTHONIOENCODING
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)


async def on_error(event: ErrorEvent) -> None:
    log.exception("unhandled error in update %s", event.update.update_id)


STARTUP_RETRY_INITIAL = 2.0
STARTUP_RETRY_MAX = 60.0

# Minutes between sweeps of expired rows. The bot is long-running, so cleaning
# only at startup meant a 24 h TTL translated to "until the next deploy".
PRUNE_EVERY_MINUTES = 30

# Seconds between GPU keep-alive probes. Measured on the school laptop: the very
# first transcription after a few idle minutes takes 1.7 s, the same call in a
# busy process takes 146 ms, and after a three-hour gap the probe itself ran
# 27.8 s. The GPU drops out of its boost state and has to be woken up, and the
# bill lands on the first real user. A short silent clip keeps it awake.
GPU_KEEPALIVE_SECONDS = 120


async def _prune_forever(storage: Storage, *, interval: float = PRUNE_EVERY_MINUTES * 60) -> None:
    """Periodically drop transcripts and dedup markers past their TTL."""
    while True:
        await asyncio.sleep(interval)
        try:
            removed = await storage.transcripts.prune()
            if removed:
                log.info("periodic prune removed %d expired transcripts", removed)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A failed sweep must not kill the loop; the next one retries.
            log.exception("periodic prune failed")


async def _gpu_keepalive(engine: Transcriber, *, interval: float = GPU_KEEPALIVE_SECONDS) -> None:
    """Decode a second of silence now and then so the GPU stays in boost.

    This is not a cache trick: the model is already in VRAM and stays there. The
    cost is that the *core* clocks fall back when the card is idle, and the next
    real message pays for the wake-up — 1.7 s after five idle minutes, 27.8 s
    after three idle hours, against 146 ms while warm. The probe is the cheapest
    thing that touches the same code path (one silent second), so it both keeps
    the clocks up and proves the model still works.

    Failures are logged and ignored: a keep-alive that crashes is worse than no
    keep-alive, and the next real request will report the real problem.
    """
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(interval)
        try:
            started = loop.time()
            transcript = await engine.transcribe(warmup_audio_path(), duration=1.0)
            log.debug(
                "gpu keep-alive: %.0f ms, %d segments",
                (loop.time() - started) * 1000,
                len(transcript.segments),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("gpu keep-alive failed", exc_info=True)


async def _connect(
    bot: Bot,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    initial_delay: float = STARTUP_RETRY_INITIAL,
    max_delay: float = STARTUP_RETRY_MAX,
) -> Any:
    """Handshake with Telegram, retrying forever on network errors.

    Telegram is reachable from this box only through a pinned datacenter IP, and
    the provider still drops individual connections. A single reset during the
    first handshake used to kill the process before polling ever started.

    Retrying here is safe and idempotent: ``getMe`` and ``deleteWebhook`` change
    nothing that a repeat would break. Non-network errors (a revoked token, a
    400) are raised immediately — retrying those would just spin.
    """
    delay = initial_delay
    attempt = 0
    while True:
        attempt += 1
        try:
            me = await bot.get_me()
            await bot.delete_webhook(drop_pending_updates=False)
            if attempt > 1:
                log.info("connected to Telegram after %d attempts", attempt)
            return me
        except TelegramNetworkError as exc:
            log.warning(
                "Telegram handshake failed (attempt %d): %s; retrying in %.0f s",
                attempt,
                exc,
                delay,
            )
            await sleep(delay)
            delay = min(delay * 2, max_delay)


async def trace_updates(event: Update) -> None:
    """Diagnostics: log every incoming update, including unhandled ones."""
    if event.guest_message:
        return  # already logged by the handler
    msg = event.message
    if msg is not None:
        log.info(
            "update message: chat=%s/%s user=%s text=%r voice=%s",
            msg.chat.id,
            msg.chat.type,
            msg.from_user.id if msg.from_user else None,
            (msg.text or "")[:60],
            bool(msg.voice),
        )
    else:
        log.info("update of another type: %s", event.event_type)


async def main() -> None:
    (ROOT / "data").mkdir(exist_ok=True)
    setup_logging()

    storage = Storage(settings.db_path, ttl_hours=settings.transcript_ttl_hours)
    await storage.open()
    pruned = await storage.transcripts.prune()
    log.info("expired transcripts pruned: %s", pruned)
    # Nothing can be generating before polling starts, so any unsettled quota
    # reservation in the table belongs to a process that died. Left alone it
    # would eat the user's free tier for a day.
    orphans = await storage.clear_pending_llm()
    if orphans:
        log.info("dropped %d orphaned LLM reservations", orphans)

    init_warmup_audio(ROOT / "data" / "tmp")
    engine = build_engine()
    await engine.warmup()

    bot = Bot(
        settings.bot_token,
        default=DefaultBotProperties(
            parse_mode="HTML",
            link_preview_is_disabled=True,
        ),
        session=session_with_fallback(settings.api_ip_fallback),
    )
    me = await _connect(bot)
    feats = []
    feats.append(f"guest={me.supports_guest_queries}")
    feats.append(f"inline={me.supports_inline_queries}")
    log.info("бот @%s запущен (%s)", me.username, " ".join(feats))
    if not me.supports_guest_queries:
        log.warning("guest mode выключен! Включи его в BotFather MiniApp -> Guest Mode")
    if me.supports_inline_queries:
        log.warning(
            "inline mode ВКЛЮЧЁН. Из-за него клиент перехватывает @%s в inline-режиме "
            "и сообщение не отправить. Выключаю автоматически.",
            me.username,
        )
        try:
            await bot.set_my_settings(supports_inline_queries=False)
            log.info("inline mode выключен")
        except Exception as exc:
            log.error("не смог выключить inline mode: %s", exc)

    limiter = RateLimiter(storage, settings)
    service = TranscriptionService(bot, engine, storage, limiter, settings)
    llm = build_llm(settings)

    # Load the model now, in the background: the first Translate click would
    # otherwise stream 7.6 GB from disk and could sit inside the 60 s generation
    # timeout. Not awaited, so a slow load never delays polling; `warmup` never
    # raises. ASR is warmed synchronously above because every message needs it.
    warmup_task = asyncio.create_task(llm.warmup())
    log.info("LLM warm-up started in the background")
    prune_task = asyncio.create_task(_prune_forever(storage))
    keepalive_task = asyncio.create_task(_gpu_keepalive(engine))
    log.info(
        "GPU keep-alive every %d s: the first message after an idle gap otherwise pays the wake-up",
        GPU_KEEPALIVE_SECONDS,
    )

    # Publish the "/" menu. Failure is non-fatal: the bot works without it.
    await register_commands(bot)

    dp = Dispatcher()
    dp["service"] = service
    dp["limiter"] = limiter
    dp["config"] = settings
    dp["storage"] = storage
    dp["llm"] = llm
    dp.errors.register(on_error)
    dp.update.register(trace_updates)
    dp.include_router(build_router())
    dp.include_router(build_callbacks_router())

    try:
        await dp.start_polling(bot, allowed_updates=ALLOWED_UPDATES)
    finally:
        for task in (warmup_task, prune_task, keepalive_task):
            if not task.done():
                task.cancel()
        await bot.session.close()
        await storage.close()
        log.info("stopped")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    exit_code = 1
    try:
        asyncio.run(main())
        exit_code = 0
    except KeyboardInterrupt:
        exit_code = 0
    finally:
        # ctranslate2 starts non-daemon worker threads and never stops them. If
        # the loop unwinds, CPython still waits for those threads at interpreter
        # exit, so the process hangs around looking alive while doing nothing —
        # Docker sees "Up" and, with the health check off, never restarts it. That
        # is how a single failed handshake left the bot dead and unreported.
        # Exiting hard after the loop is done is the only reliable way out.
        logging.shutdown()
        os._exit(exit_code)
