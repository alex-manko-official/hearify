"""M1: разведка guest mode (автоматический режим).

На каждый guest-запрос отвечает через answerGuestQuery с задержкой из списка DELAYS
(по порядку), логирует результат в probe_updates/probe_log.txt.

Запуск: python scripts/probe_guest.py
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.types import (
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "probe_updates"
OUT.mkdir(exist_ok=True)
LOG = OUT / "probe_log.txt"

DELAYS = [0, 5, 15, 30, 60, 120]

BOT_TOKEN = None
for line in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines():
    if line.strip().startswith("BOT_TOKEN="):
        BOT_TOKEN = line.split("=", 1)[1].strip()

dp = Dispatcher()
counter = {"n": 0, "ready": None}
last_guest = {"msg": None, "inline_message_id": None}


def log(text: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    line = f"[{stamp}] {text}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        sys.stdout.write(line.encode("ascii", "backslashreplace").decode() + "\n")
        sys.stdout.flush()
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def dump(update: Update) -> Path:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = OUT / f"update-{ts}-{update.update_id}.json"
    path.write_text(
        json.dumps(
            update.model_dump(mode="json", exclude_none=True),
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def summary(update: Update) -> list[str]:
    kind = update.event_type
    msg = update.guest_message or update.message
    lines = [f"[{kind}] update_id={update.update_id}"]
    if not msg:
        return lines
    lines.append(f"  chat: id={msg.chat.id} type={msg.chat.type} title={msg.chat.title!r}")
    if msg.from_user:
        lines.append(
            f"  from: id={msg.from_user.id} name={msg.from_user.full_name} "
            f"username=@{msg.from_user.username}"
        )
    lines.append(f"  text: {msg.text!r} caption={msg.caption!r}")
    lines.append(
        f"  content: voice={bool(msg.voice)} audio={bool(msg.audio)} "
        f"video_note={bool(msg.video_note)} video={bool(msg.video)} "
        f"document={bool(msg.document)}"
    )
    if msg.voice:
        lines.append(
            f"  VOICE: dur={msg.voice.duration}s mime={msg.voice.mime_type} "
            f"size={msg.voice.file_size}"
        )
    rt = msg.reply_to_message
    if rt:
        lines.append(
            f"  reply_to: id={rt.message_id} from={getattr(rt.from_user, 'full_name', None)}"
        )
        lines.append(
            f"    reply: voice={bool(rt.voice)} audio={bool(rt.audio)} "
            f"video_note={bool(rt.video_note)} video={bool(rt.video)} "
            f"document={bool(rt.document)}"
        )
        if rt.voice:
            lines.append(f"    REPLY VOICE dur={rt.voice.duration}s mime={rt.voice.mime_type}")
        if rt.audio:
            lines.append(f"    REPLY AUDIO dur={rt.audio.duration}s")
        if rt.video_note:
            lines.append(f"    REPLY VIDEO_NOTE dur={rt.video_note.duration}s")
    else:
        lines.append("  reply_to: NONE")
    if msg.guest_query_id:
        lines.append(f"  guest_query_id={msg.guest_query_id}")
    if msg.guest_bot_caller_user:
        lines.append(f"  caller_user={msg.guest_bot_caller_user.id}")
    if msg.guest_bot_caller_chat:
        lines.append(f"  caller_chat={msg.guest_bot_caller_chat.id}")
    if msg.entities:
        lines.append(f"  entities={[(e.type, e.offset, e.length) for e in msg.entities]}")
    return lines


def article(text: str) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=f"probe-{int(time.time() * 1000)}",
        title="Hearify",
        input_message_content=InputTextMessageContent(message_text=text),
    )


@dp.update()
async def on_any(update: Update) -> None:
    path = dump(update)
    for line in summary(update):
        log(line)
    log(f"  dumped -> {path.name}")

    if not update.guest_message:
        return

    msg = update.guest_message
    last_guest["msg"] = msg
    idx = counter["n"]
    counter["n"] += 1
    delay = DELAYS[idx] if idx < len(DELAYS) else 0

    log(f"  >> guest #{idx + 1}: отвечаю через {delay}s")
    await asyncio.sleep(delay)
    t0 = time.monotonic()
    try:
        sent = await msg.answer_guest_query(
            result=article(f"probe #{idx + 1}: ответ с задержкой {delay}s")
        )
        dt = (time.monotonic() - t0) * 1000
        last_guest["inline_message_id"] = sent.inline_message_id
        log(f"  RESULT #{idx + 1}: OK delay={delay}s rtt={dt:.0f}ms id={sent.inline_message_id}")
    except Exception as exc:
        dt = (time.monotonic() - t0) * 1000
        log(f"  RESULT #{idx + 1}: FAIL delay={delay}s rtt={dt:.0f}ms {type(exc).__name__}: {exc}")


@dp.message()
async def on_message(message) -> None:
    text = (message.text or "").strip().lower()
    if text.startswith("/edit") and last_guest["inline_message_id"]:
        await message.bot.edit_message_text(
            inline_message_id=last_guest["inline_message_id"],
            text="edited by probe",
        )
        await message.answer("edit OK")
    elif text.startswith("/stats"):
        await message.answer(f"guest-запросов: {counter['n']}, задержки: {DELAYS}")


async def main() -> None:
    bot = Bot(BOT_TOKEN)
    await bot.delete_webhook(drop_pending_updates=False)
    me = await bot.get_me()
    log(f"bot @{me.username} id={me.id} guest_supported={me.supports_guest_queries}")
    log(f"задержки по порядку: {DELAYS}")
    log("слушаю. В группе: reply на голосовое + @HearifyBot")
    await dp.start_polling(bot, allowed_updates=["message", "guest_message"])


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
