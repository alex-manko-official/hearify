"""Точка входа: сборка зависимостей, polling, graceful shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import logging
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
    llm = build_llm(settings)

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
        await bot.session.close()
        await storage.close()
        log.info("stopped")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
