"""Финальная проверка фазы 2: редактирование guest-сообщения по inline_message_id.

Проверяет то, на чём держится вся фаза:
  editMessageText(inline_message_id=...)  для сообщения, отправленного answerGuestQuery
  editMessageReplyMarkup(inline_message_id=...)  — снятие клавиатуры

Плюс возвращает callback_query_mode в default.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from aiogram import Bot, Dispatcher
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Message,
    Update,
)
from app.config import settings
from app.telegram_transport import session_with_fallback

OUT = ROOT / "probe_updates"
OUT.mkdir(exist_ok=True)
LOG = OUT / "verify_log.txt"

dp = Dispatcher()


def log(text: str) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {text}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        sys.stdout.write(line.encode("ascii", "backslashreplace").decode() + "\n")
        sys.stdout.flush()
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⏱ Test edit", callback_data="v:edit"),
                InlineKeyboardButton(text="⌨️ Test markup", callback_data="v:markup"),
            ]
        ]
    )


@dp.guest_message()
async def on_guest(message: Message) -> None:
    log(f"GUEST chat={message.chat.id} qid={message.guest_query_id}")
    sent = await message.answer_guest_query(
        result=InlineQueryResultArticle(
            id=f"v-{int(time.time() * 1000)}",
            title="Verify",
            input_message_content=InputTextMessageContent(
                message_text="VERIFY: нажми «Test edit» — текст должен смениться.",
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ),
            reply_markup=kb(),
        )
    )
    log(f"  sent inline_message_id={sent.inline_message_id}")


@dp.callback_query()
async def on_cb(cb: CallbackQuery, bot: Bot) -> None:
    log(f"CALLBACK data={cb.data!r} inline_id={cb.inline_message_id!r}")

    if cb.inline_message_id is None:
        log("  !! нет inline_message_id — это не guest-сообщение")
        await bot.answer_callback_query(cb.id, text="no inline id")
        return

    if cb.data == "v:edit":
        try:
            await bot.edit_message_text(
                inline_message_id=cb.inline_message_id,
                text="✅ <b>EDIT WORKS</b>\nТекст заменён по inline_message_id.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⌨️ Снять клавиатуру", callback_data="v:markup"
                            ),
                        ]
                    ]
                ),
            )
            log("  EDIT: OK")
            await bot.answer_callback_query(cb.id, text="edit ok")
        except Exception as exc:
            log(f"  EDIT: FAIL {type(exc).__name__}: {exc}")
            await bot.answer_callback_query(cb.id, text="edit failed", show_alert=True)

    elif cb.data == "v:markup":
        try:
            await bot.edit_message_reply_markup(
                inline_message_id=cb.inline_message_id, reply_markup=None
            )
            log("  MARKUP: OK (клавиатура снята)")
            await bot.answer_callback_query(cb.id, text="markup ok")
        except Exception as exc:
            log(f"  MARKUP: FAIL {type(exc).__name__}: {exc}")
            await bot.answer_callback_query(cb.id, text="markup failed", show_alert=True)


@dp.update()
async def on_any(update: Update) -> None:
    path = OUT / f"verify-{update.update_id}.json"
    path.write_text(
        json.dumps(update.model_dump(mode="json", exclude_none=True), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


@dp.message()
async def on_message(message: Message, bot: Bot) -> None:
    if (message.text or "").startswith("/mode"):
        me = await bot.get_me()
        await bot.set_my_settings(callback_query_mode="default")
        await message.answer(
            f"callback_query_mode возвращён в default.\n"
            f"inline={me.supports_inline_queries} guest={me.supports_guest_queries}"
        )
        log("mode -> default")
    elif (message.text or "").startswith("/start"):
        await message.answer(
            "Verify: reply to a voice message with @HearifyBot, then press Test edit.\n"
            "/mode - reset callback_query_mode to default"
        )


async def main() -> None:
    bot = Bot(settings.bot_token, session=session_with_fallback(settings.api_ip_fallback))
    await bot.delete_webhook(drop_pending_updates=False)
    await bot.set_my_settings(callback_query_mode="default")
    log("callback_query_mode -> default (сброс после probe)")
    me = await bot.get_me()
    log(f"verify на @{me.username} guest={me.supports_guest_queries}")
    try:
        await dp.start_polling(bot, allowed_updates=["message", "guest_message", "callback_query"])
    finally:
        await bot.session.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
