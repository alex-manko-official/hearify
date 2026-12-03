"""M1 phase-2 recon: three experiments that decide whether the button layer lives.

Э1. Can a guest bot send a chat action (typing) into a chat it is not a member of?
Э2. Do callback buttons inside a guest message work? (does a CallbackQuery arrive?)
Э3. What does callback_query_mode="inline" do to buttons in the private chat?

Run:  python scripts/probe_phase2.py
Logs: probe_updates/phase2_log.txt (plus full JSON dumps per update)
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
LOG = OUT / "phase2_log.txt"

dp = Dispatcher()
state: dict[str, object] = {
    "last_guest_chat_id": None,
    "last_guest_inline_id": None,
    "private_inline_id": None,
    "private_chat_id": None,
    "private_msg_id": None,
    "e1_done": False,
    "e2_sent": False,
    "e3_mode_set": False,
}


def log(text: str) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {text}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        sys.stdout.write(line.encode("ascii", "backslashreplace").decode() + "\n")
        sys.stdout.flush()
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def dump(update: Update, tag: str) -> Path:
    path = OUT / f"phase2-{tag}-{update.update_id}.json"
    path.write_text(
        json.dumps(update.model_dump(mode="json", exclude_none=True), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def keyboard(tag: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⏱ Timestamps", callback_data=f"{tag}:times"),
                InlineKeyboardButton(text="🗑 Delete", callback_data=f"{tag}:del"),
            ]
        ]
    )


def article(text: str, tag: str) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=f"p2-{tag}-{int(time.time() * 1000)}",
        title="Probe",
        input_message_content=InputTextMessageContent(
            message_text=text,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        ),
        reply_markup=keyboard(tag),
    )


# ---------------------------------------------------------------- experiments


async def exp1_chat_action(bot: Bot, chat_id: int) -> None:
    """Э1: typing в чужом чате."""
    log(f"Э1: sendChatAction -> chat_id={chat_id}")
    for action in ("typing",):
        try:
            ok = await bot.send_chat_action(chat_id=chat_id, action=action)
            log(f"Э1 RESULT: {action} -> OK ({ok})")
        except Exception as exc:
            log(f"Э1 RESULT: {action} -> FAIL {type(exc).__name__}: {exc}")


async def exp2_guest_buttons(message: Message) -> None:
    """Э2: отправить guest-ответ с клавиатурой, ждём нажатие."""
    log("Э2: отправляю guest-ответ с кнопками")
    try:
        sent = await message.answer_guest_query(
            result=article(
                "Э2: нажми любую кнопку под этим сообщением.",
                tag="e2",
            )
        )
        state["last_guest_inline_id"] = sent.inline_message_id
        log(f"Э2 SENT inline_message_id={sent.inline_message_id}")
        log("Э2: ЖДУ НАЖАТИЯ. Если callback_query не придёт — кнопки в guest не работают.")
    except Exception as exc:
        log(f"Э2 SEND FAILED: {type(exc).__name__}: {exc}")


async def exp3_set_mode(bot: Bot) -> None:
    """Э3: включить callback_query_mode=inline и перепроверить личку."""
    log("Э3: setMySettings(callback_query_mode='inline')")
    try:
        await bot.set_my_settings(callback_query_mode="inline")
        state["e3_mode_set"] = True
        log("Э3: режим установлен. Теперь нажми кнопку в ЛИЧКЕ с ботом.")
    except Exception as exc:
        log(f"Э3 FAILED: {type(exc).__name__}: {exc}")


# ------------------------------------------------------------------- handlers


@dp.update()
async def on_any(update: Update) -> None:
    tag = "update"
    path = dump(update, tag)
    log(f"update type={update.event_type} id={update.update_id} -> {path.name}")


@dp.guest_message()
async def on_guest(message: Message, bot: Bot) -> None:
    chat_id = message.chat.id
    log(
        f"GUEST: chat={chat_id} type={message.chat.type} "
        f"qid={message.guest_query_id} "
        f"reply_voice={bool(message.reply_to_message and message.reply_to_message.voice)}"
    )
    state["last_guest_chat_id"] = chat_id

    if not state["e1_done"]:
        state["e1_done"] = True
        await exp1_chat_action(bot, chat_id)

    if not state["e2_sent"]:
        state["e2_sent"] = True
        await exp2_guest_buttons(message)
    else:
        # повторные вызовы: просто отвечаем, чтобы не мешать
        with contextlib.suppress(Exception):
            await message.answer_guest_query(result=article("ok", tag="e2b"))


@dp.callback_query()
async def on_callback(cb: CallbackQuery, bot: Bot) -> None:
    log("=" * 60)
    log(f"CALLBACK: data={cb.data!r}")
    log(f"  inline_message_id = {cb.inline_message_id!r}")
    log(f"  message present   = {cb.message is not None}")
    if cb.message is not None:
        log(f"  message.chat_id   = {cb.message.chat.id}")
        log(f"  message.message_id= {cb.message.message_id}")
        log(f"  message types     = {type(cb.message).__name__}")
    log(f"  mode set by probe = {state['e3_mode_set']}")
    log("=" * 60)
    with contextlib.suppress(Exception):
        await bot.answer_callback_query(
            callback_query_id=cb.id,
            text=f"inline_id={'yes' if cb.inline_message_id else 'no'}",
        )


@dp.message()
async def on_message(message: Message, bot: Bot) -> None:
    text = (message.text or "").strip()
    low = text.lower()

    if low.startswith("/btn"):
        # кнопки в личке (для Э3)
        state["private_chat_id"] = message.chat.id
        sent = await message.answer(
            "Э3: кнопки в личке. Нажми любую.",
            reply_markup=keyboard("e3"),
        )
        state["private_msg_id"] = sent.message_id
        log(f"личка: отправил кнопки chat={message.chat.id} msg={sent.message_id}")
        return

    if low.startswith("/e1"):
        await exp1_chat_action(bot, message.chat.id)
        return

    if low.startswith("/e3"):
        await exp3_set_mode(bot)
        return

    if low.startswith("/status"):
        await message.answer("probe state:\n" + "\n".join(f"{k} = {v}" for k, v in state.items()))
        return

    if low.startswith("/start") or low.startswith("/help"):
        await message.answer(
            "Probe commands:\n"
            "/btn — кнопки в личке (Э3)\n"
            "/e3 — включить callback_query_mode=inline\n"
            "/e1 — typing в этот чат\n"
            "/status — состояние\n\n"
            "В группе: reply на голосовое + @HearifyBot → запустится Э1 и Э2."
        )


async def main() -> None:
    bot = Bot(
        settings.bot_token,
        session=session_with_fallback(settings.api_ip_fallback),
    )
    await bot.delete_webhook(drop_pending_updates=False)
    me = await bot.get_me()
    log(f"probe на @{me.username} (guest={me.supports_guest_queries})")
    log("сценарий: 1) голосовое+@бот в группе  2) нажать кнопку под ответом")
    log("          3) /btn в личке  4) /e3  5) нажать кнопку в личке")
    try:
        await dp.start_polling(
            bot,
            allowed_updates=["message", "guest_message", "callback_query"],
        )
    finally:
        await bot.session.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
