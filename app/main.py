"""Точка входа: сборка зависимостей, polling, graceful shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from pathlib import Path

# Позволяет запускать `python app\main.py` без -m и без PYTHONPATH.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.types import ErrorEvent, Update

from app.asr.engine import build_engine, init_warmup_audio
from app.config import ROOT, settings
from app.handlers.callbacks import build_router as build_callbacks_router
from app.handlers.guest import build_router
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


async def heartbeat_loop(stop: asyncio.Event) -> None:
    """Touch data/heartbeat каждые 30 с — признак живого поллинга.

    Слушает ли бот порт? Нет, поэтому healthcheck в Docker проверяет mtime
    этого файла. Зависший polling перестаёт его обновлять.
    """
    path = ROOT / "data" / "heartbeat"
    while not stop.is_set():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError:
            log.warning("heartbeat: не смог обновить %s", path, exc_info=True)
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
        except TimeoutError:
            continue


async def on_error(event: ErrorEvent) -> None:
    log.exception("unhandled error in update %s", event.update.update_id)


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

    # Start before anything slow: the cold start downloads the model (minutes),
    # and the healthcheck's start-period must cover that with a live heartbeat.
    hb_stop = asyncio.Event()
    hb_task = asyncio.create_task(heartbeat_loop(hb_stop))

    storage = Storage(settings.db_path, ttl_hours=settings.transcript_ttl_hours)
    await storage.open()
    await storage.prune_seen()
    pruned = await storage.transcripts.prune()
    log.info("expired transcripts pruned: %s", pruned)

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
    me = await bot.get_me()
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

    await bot.delete_webhook(drop_pending_updates=False)

    limiter = RateLimiter(storage, settings)
    service = TranscriptionService(bot, engine, storage, limiter, settings)

    dp = Dispatcher()
    dp["service"] = service
    dp["limiter"] = limiter
    dp["config"] = settings
    dp["storage"] = storage
    dp.errors.register(on_error)
    dp.update.register(trace_updates)
    dp.include_router(build_router())
    dp.include_router(build_callbacks_router())

    try:
        await dp.start_polling(bot, allowed_updates=ALLOWED_UPDATES)
    finally:
        hb_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await hb_task
        await bot.session.close()
        await storage.close()
        log.info("stopped")


def _exit_after_fatal(exc_type, exc, tb) -> None:
    """Fatal error must actually end the process.

    Once a WhisperModel is loaded, ctranslate2 keeps non-daemon threads alive and
    the interpreter never leaves `asyncio.run()` — it sleeps forever with exit
    code unset. In a container that is the worst case: the process looks alive
    while the bot is dead, so `restart: unless-stopped` never fires.
    """
    if issubclass(exc_type, (SystemExit, KeyboardInterrupt)):
        return
    log.critical("fatal: exiting with code 1", exc_info=(exc_type, exc, tb))
    logging.shutdown()
    os._exit(1)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    # asyncio.run() does not exit while ctranslate2 threads are alive, so the
    # exit code must be set by hand (see _exit_after_fatal).
    code = 1
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        code = 130
    except Exception:
        log.critical("fatal: exiting with code 1", exc_info=True)
    else:
        code = 0
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
