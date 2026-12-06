"""Обработчик нажатий на кнопки под расшифровкой.

Адресация сообщения универсальная (проверено в M1 на живом боте):
  - guest-сообщение  -> cb.inline_message_id
  - обычное сообщение -> cb.message.chat.id + cb.message.message_id

В дефолтном callback_query_mode гость приходит с inline_message_id и без
message, личка — наоборот. В режиме "inline" личка тоже придёт с inline id,
поэтому target вычисляется одним правилом, а не двумя ветками.
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from app import texts_actions
from app.config import Settings
from app.llm import prompts
from app.llm.engine import LlmTimeout, LlmUnavailable, TextGenerator
from app.services import animation
from app.services import keyboards as kb
from app.services.formatting import as_prose, escape, fit_escaped, plain, unescape
from app.services.limits import RateLimiter
from app.services.media import VoiceTarget, fmt_duration
from app.services.transcribe import TranscriptionService
from app.storage.db import Storage
from app.storage.transcripts import STATE_OK, STATE_TIMES, TranscriptRecord, message_key

log = logging.getLogger(__name__)


def _target(cb: CallbackQuery) -> tuple[str | None, int | None, int | None]:
    """(inline_message_id, chat_id, message_id) — ровно один вариант заполнен."""
    if cb.inline_message_id:
        return cb.inline_message_id, None, None
    if cb.message is not None and not _is_inaccessible(cb):
        return None, cb.message.chat.id, cb.message.message_id
    return None, None, None


def _is_inaccessible(cb: CallbackQuery) -> bool:
    # InaccessibleMessage имеет date == 0
    msg = cb.message
    return msg is not None and getattr(msg, "date", 1) == 0


def _storage_key(inline_id: str | None, chat_id: int | None, message_id: int | None) -> str:
    if inline_id:
        return inline_id
    assert chat_id is not None and message_id is not None
    return message_key(chat_id, message_id)


async def _edit(
    bot: Bot,
    *,
    inline_message_id: str | None,
    chat_id: int | None,
    message_id: int | None,
    text: str,
    markup: InlineKeyboardMarkup | None,
) -> None:
    if inline_message_id:
        await bot.edit_message_text(
            inline_message_id=inline_message_id, text=text, reply_markup=markup
        )
    else:
        assert chat_id is not None and message_id is not None
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup
        )


async def on_action(
    cb: CallbackQuery,
    callback_data: kb.TranscriptAction,
    bot: Bot,
    storage: Storage,
    config: Settings,
    service: TranscriptionService,
    llm: TextGenerator,
    limiter: RateLimiter,
) -> None:
    inline_id, chat_id, message_id = _target(cb)
    action = callback_data.action
    key = _storage_key(inline_id, chat_id, message_id) if (inline_id or chat_id) else None

    try:
        if action == kb.ACTION_DELETE:
            await _do_delete(bot, cb, storage, key, inline_id, chat_id, message_id)
            return

        rec = await storage.transcripts.get(key) if key else None
        if rec is None:
            await cb.answer(texts_actions.STALE, show_alert=True)
            await _strip_keyboard(bot, inline_id, chat_id, message_id)
            return

        if rec.user_id != (cb.from_user.id if cb.from_user else 0):
            await cb.answer(texts_actions.NOT_ALLOWED_CB, show_alert=True)
            return

        if action == kb.ACTION_TIMES:
            await _do_times(
                cb,
                bot,
                rec,
                config,
                key=key,
                storage=storage,
                want_times=callback_data.arg != "plain",
            )
        elif action == kb.ACTION_BACK:
            # Submenus (more, rerun, translate) leave the message showing a
            # question or a different keyboard. "Back" must restore the
            # transcript and the main keyboard without toggling anything:
            # switching the view here would mean the user has to press Back
            # twice to get where they were.
            await cb.answer()
            await _restore(cb, bot, rec, config, inline_id, chat_id, message_id)
        elif action == kb.ACTION_MORE:
            await cb.answer()
            await _edit(
                bot,
                inline_message_id=inline_id,
                chat_id=chat_id,
                message_id=message_id,
                text=view_text(rec, config),
                markup=kb.more_keyboard(
                    timestamps_visible=rec.state == STATE_TIMES,
                    gpu_actions=config.gpu_actions,
                ),
            )
        elif action == kb.ACTION_RERUN and not callback_data.arg:
            # первый клик: показать выбор языка
            await cb.answer()
            await _edit(
                bot,
                inline_message_id=inline_id,
                chat_id=chat_id,
                message_id=message_id,
                text=rec.text_html,
                markup=kb.rerun_keyboard(
                    timestamps_visible=rec.state == STATE_TIMES,
                    gpu_actions=config.gpu_actions,
                ),
            )
        elif action == kb.ACTION_RERUN:
            await _do_rerun(
                cb,
                bot,
                rec,
                key,
                storage,
                service,
                config,
                limiter,
                language=callback_data.arg,
                inline_id=inline_id,
                chat_id=chat_id,
                message_id=message_id,
            )
        elif action == kb.ACTION_TRANSLATE and not callback_data.arg:
            # first click: pick the target language
            await cb.answer()
            await _edit(
                bot,
                inline_message_id=inline_id,
                chat_id=chat_id,
                message_id=message_id,
                text=texts_actions.TRANSLATE_CHOOSE,
                markup=kb.translate_keyboard(
                    timestamps_visible=rec.state == STATE_TIMES,
                ),
            )
        elif action in kb.GPU_ONLY:
            await _do_llm(
                cb,
                bot,
                rec,
                key,
                storage,
                config,
                llm,
                limiter,
                action=action,
                arg=callback_data.arg,
                inline_id=inline_id,
                chat_id=chat_id,
                message_id=message_id,
            )
        else:
            await cb.answer(texts_actions.CALLBACK_EXPIRED, show_alert=True)

    except TelegramBadRequest as exc:
        text = str(exc)
        log.warning("callback %s failed: %s", action, text)
        if "message is not modified" in text:
            await _safe_answer(cb)
        elif "message to edit not found" in text or "MESSAGE_ID_INVALID" in text:
            await _safe_answer(cb, texts_actions.STALE, show_alert=True)
        else:
            await _safe_answer(cb, texts_actions.ACTION_FAILED.format(detail=escape(text))[:200])
    except Exception:
        log.exception("callback %s crashed", action)
        await _safe_answer(cb, texts_actions.ACTION_FAILED.format(detail="internal error")[:200])


async def _safe_answer(
    cb: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    """Answer the callback, tolerating one that was already answered.

    Several paths answer early (with "busy") and only fail later. Telegram
    rejects the second answer with a 400 and the client shows nothing, which
    used to turn a recoverable error into a logged traceback on top of a silent
    failure. Re-answering is best-effort: the message body carries the notice.
    """
    try:
        if text is None:
            await cb.answer()
        else:
            await cb.answer(text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        log.debug("callback answer ignored: %s", exc)


async def _do_delete(
    bot: Bot,
    cb: CallbackQuery,
    storage: Storage,
    key: str | None,
    inline_id: str | None,
    chat_id: int | None,
    message_id: int | None,
) -> None:
    """Clear the message and forget the transcript.

    Forgetting matters: without it the text and the original file_id sat in
    SQLite until the TTL passed, while the button said "deleted". Someone who
    presses Delete expects the bot to no longer have it.
    """
    await cb.answer(texts_actions.DELETED)
    # Storage first and independently of Telegram: if the API call fails, the
    # user was still told the text is gone, so it must be gone.
    if key is not None:
        try:
            await storage.transcripts.delete(key)
        except Exception:
            log.exception("could not delete transcript row %s", key)
    if inline_id:
        # guest-сообщение можно только очистить: нет chat/message id для deleteMessage
        await bot.edit_message_text(
            inline_message_id=inline_id,
            text=texts_actions.DELETED,
            reply_markup=None,
        )
    else:
        assert chat_id is not None and message_id is not None
        await bot.delete_message(chat_id=chat_id, message_id=message_id)


async def _strip_keyboard(
    bot: Bot, inline_id: str | None, chat_id: int | None, message_id: int | None
) -> None:
    try:
        if inline_id:
            await bot.edit_message_reply_markup(inline_message_id=inline_id, reply_markup=None)
        elif chat_id is not None and message_id is not None:
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id, reply_markup=None
            )
    except TelegramBadRequest as exc:
        log.debug("could not strip keyboard: %s", exc)


async def _do_times(
    cb: CallbackQuery,
    bot: Bot,
    rec: TranscriptRecord,
    config: Settings,
    *,
    key: str | None,
    storage: Storage,
    want_times: bool,
) -> None:
    inline_id, chat_id, message_id = _target(cb)
    state = STATE_TIMES if want_times else STATE_OK
    # Set the state before rendering: the view is built from it, so rendering
    # first would draw the old view (the header would say "Plain text" while
    # the body shows timestamps).
    rec.state = state
    await cb.answer()
    await _edit(
        bot,
        inline_message_id=inline_id,
        chat_id=chat_id,
        message_id=message_id,
        text=view_text(rec, config),
        markup=kb.main_keyboard(timestamps_visible=want_times, gpu_actions=config.gpu_actions),
    )
    # Persist it: More/Back rebuild the message from the record, and a state
    # that lives only in this one callback's memory makes them come back
    # with the wrong view.
    if key is not None:
        await storage.transcripts.set_state(key, state)


async def _do_rerun(
    cb: CallbackQuery,
    bot: Bot,
    rec: TranscriptRecord,
    key: str,
    storage: Storage,
    service: TranscriptionService,
    config: Settings,
    limiter: RateLimiter,
    *,
    language: str,
    inline_id: str | None,
    chat_id: int | None,
    message_id: int | None,
) -> None:
    """Перераспознать исходное голосовое с явно заданным языком."""
    if not rec.file_id:
        await cb.answer(texts_actions.RERUN_NO_FILE, show_alert=True)
        return

    # Re-running is real GPU work on the same audio, so it is subject to the
    # same burst limit as a fresh voice message. Without this the button was a
    # free bypass of RATE_PER_USER_MINUTE / RATE_PER_USER_HOUR.
    ok, reason = await limiter.acquire(rec.user_id)
    if not ok:
        # The callback has not been answered yet in this branch, so the alert
        # is the first answer. Answering twice is a 400 from Telegram and the
        # reason would never be shown.
        await cb.answer(
            texts_actions.RERUN_TOO_FREQUENT.format(suffix=f" ({reason})" if reason else ""),
            show_alert=True,
        )
        return

    await cb.answer(texts_actions.RERUN_BUSY)
    await _edit(
        bot,
        inline_message_id=inline_id,
        chat_id=chat_id,
        message_id=message_id,
        text=texts_actions.RERUN_BUSY,
        markup=None,
    )

    target = VoiceTarget(
        file_id=rec.file_id,
        duration=int(rec.duration),
        mime_type=None,
        file_size=None,
        suffix=rec.suffix or ".oga",
    )

    async def edit_live(text: str) -> None:
        await _edit(
            bot,
            inline_message_id=inline_id,
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            markup=None,
        )

    live = animation.LiveText(
        edit_live if config.live_text else None,
        limit=config.max_message_chars,
        interval=config.stream_interval,
        start_text=texts_actions.RERUN_BUSY,
    )
    await live.start()
    try:
        result = await service.run(
            target,
            user_id=rec.user_id,
            chat_id=rec.chat_id,
            language=language,
            on_partial=live.push,
        )
    finally:
        await live.stop()

    if not result.ok:
        log.warning("rerun failed key=%s: %s", key, result.detail)
        # The callback was already answered with "Transcribing again…" before
        # the run, so a second answer would be rejected by Telegram. The
        # restored message is the only place left to say it went wrong.
        await _edit(
            bot,
            inline_message_id=inline_id,
            chat_id=chat_id,
            message_id=message_id,
            text=fit_escaped(
                f"{fit_escaped(view_text(rec, config), max(config.max_message_chars - 300, 200))}"
                f"\n\n{texts_actions.RERUN_FAILED}",
                config.max_message_chars,
            ),
            markup=kb.main_keyboard(
                timestamps_visible=rec.state == STATE_TIMES,
                gpu_actions=config.gpu_actions,
            ),
        )
        return

    await storage.transcripts.update_result(
        key,
        text_html=result.text,
        segments=result.segments,
        language=result.language,
    )
    label = "auto" if language == "auto" else language
    await _edit(
        bot,
        inline_message_id=inline_id,
        chat_id=chat_id,
        message_id=message_id,
        text=result.text,
        markup=kb.main_keyboard(timestamps_visible=False, gpu_actions=config.gpu_actions),
    )
    log.info("rerun ok key=%s lang=%s chars=%d", key, label, len(result.text))


async def _do_llm(
    cb: CallbackQuery,
    bot: Bot,
    rec: TranscriptRecord,
    key: str,
    storage: Storage,
    config: Settings,
    llm: TextGenerator,
    limiter: RateLimiter,
    *,
    action: str,
    arg: str,
    inline_id: str | None,
    chat_id: int | None,
    message_id: int | None,
) -> None:
    """Translate or summarize the transcript with the local model."""
    user_id = cb.from_user.id if cb.from_user else 0

    # Quota first: no point loading a 4.5 GB model to refuse the request.
    allowed, reason = await limiter.acquire_llm(user_id, action)
    if not allowed:
        await cb.answer(reason or texts_actions.LLM_FAILED[:200], show_alert=True)
        return

    busy = (
        texts_actions.TRANSLATE_BUSY
        if action == kb.ACTION_TRANSLATE
        else texts_actions.SUMMARIZE_BUSY
    )
    await cb.answer(busy)

    async def edit(text: str) -> None:
        await _edit(
            bot,
            inline_message_id=inline_id,
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            markup=None,
        )

    await _edit(
        bot,
        inline_message_id=inline_id,
        chat_id=chat_id,
        message_id=message_id,
        text=busy,
        markup=None,
    )

    source = unescape(rec.text_html)  # model must see real characters, not entities
    if action == kb.ACTION_TRANSLATE:
        system, user = prompts.translate_prompt(source)
        lang_code = arg or "en"
        if lang_code == "ru":
            system = system.replace("into English", "into Russian")
        header = texts_actions.TRANSLATE_RESULT_HEADER.format(
            lang="Russian" if lang_code == "ru" else "English"
        )
    else:
        system, user = prompts.summarize_prompt(source)
        header = texts_actions.SUMMARIZE_HEADER

    def render(answer_so_far: str) -> str:
        """The message body for the answer decoded so far.

        The header stays put from the first character, so the finished message
        does not jump when the real text replaces the last frame.
        """
        body = plain(as_prose(answer_so_far) if action == kb.ACTION_SUMMARIZE else answer_so_far)
        if not body:
            return busy
        return fit_escaped(f"{header}\n\n{body}{animation.GROWING}", config.max_message_chars)

    live = animation.LiveText(
        edit if config.live_text else None,
        limit=config.max_message_chars,
        interval=config.stream_interval,
        start_text=busy,
        render=render,
    )

    async def push(answer_so_far: str) -> None:
        await live.push_text(answer_so_far)

    # The live text must be stopped *before* the error path restores the
    # original transcript, otherwise a parked push would overwrite it. So the
    # failure is captured and handled after `stop()`, never inside the except.
    failure: Exception | None = None
    answer = ""
    await live.start()
    try:
        # In a private chat the "typing…" hint is visible next to the avatar,
        # which reads better than a single static message. Costs nothing extra.
        if chat_id is not None:
            async with animation.Typing(bot, chat_id):
                answer = await asyncio.wait_for(
                    llm.generate(
                        system,
                        user,
                        on_token=push if config.live_text else None,
                    ),
                    timeout=config.llm_timeout_seconds,
                )
        else:
            answer = await asyncio.wait_for(
                llm.generate(
                    system,
                    user,
                    on_token=push if config.live_text else None,
                ),
                timeout=config.llm_timeout_seconds,
            )
    except Exception as exc:
        failure = exc
    finally:
        await live.stop()

    # Every failure below ends the same way: release the reservation, put the
    # transcript back, and say why. The callback was answered with `busy`
    # before the model ran, so calling `cb.answer` again would be rejected by
    # Telegram ("query is too old or query ID is invalid") and the reason would
    # never reach the user. The notice goes into the message body instead.
    if isinstance(failure, LlmUnavailable):
        notice = texts_actions.LLM_UNAVAILABLE
    elif isinstance(failure, TimeoutError | LlmTimeout):
        log.warning("llm timeout action=%s key=%s", action, key)
        notice = texts_actions.LLM_FAILED
    elif failure is not None:
        log.error("llm failed action=%s key=%s", action, key, exc_info=failure)
        notice = texts_actions.LLM_FAILED
    else:
        answer = (answer or "").strip()
        if answer:
            notice = None
        else:
            log.warning("llm returned empty answer action=%s key=%s", action, key)
            notice = texts_actions.LLM_FAILED

    if notice is not None:
        await limiter.record_llm(user_id, action, ok=False)
        await _restore(cb, bot, rec, config, inline_id, chat_id, message_id, notice=notice)
        return

    await limiter.record_llm(user_id, action, ok=True)
    # Summaries must be prose. The prompt says so, but a 7B model can still answer
    # with a list; flattening it keeps the message readable instead of showing raw
    # "- " markers that Telegram renders as literal text.
    body = plain(as_prose(answer) if action == kb.ACTION_SUMMARIZE else answer)
    # A 1024-token answer can exceed one Telegram message after escaping.
    text = fit_escaped(f"{header}\n\n{body}", config.max_message_chars)
    await _edit(
        bot,
        inline_message_id=inline_id,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        markup=kb.back_keyboard(
            timestamps_visible=rec.state == STATE_TIMES,
            gpu_actions=config.gpu_actions,
        ),
    )
    log.info(
        "llm ok action=%s key=%s lang=%s chars=%d",
        action,
        key,
        arg or "-",
        len(body),
    )


async def _restore(
    cb: CallbackQuery,
    bot: Bot,
    rec: TranscriptRecord,
    config: Settings,
    inline_id: str | None,
    chat_id: int | None,
    message_id: int | None,
    *,
    notice: str | None = None,
) -> None:
    """Put the transcript back so the message is never left with 'busy'.

    Restores the view the user was in, not always the plain one: after entering
    More from the timestamps view, Back must return to the timestamps view.

    `notice` is appended when the action failed. The callback has already been
    answered by then, so this message is the only place the reason can appear.
    """
    text = view_text(rec, config)
    if notice:
        # Reserve room for the notice: trimming the combined string would cut
        # the notice off the end and keep the transcript, which is exactly
        # backwards — the transcript is still stored and reachable.
        budget = max(config.max_message_chars - len(notice) - 2, 200)
        text = fit_escaped(text, budget)
        text = fit_escaped(f"{text}\n\n{notice}", config.max_message_chars)
    await _edit(
        bot,
        inline_message_id=inline_id,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        markup=kb.main_keyboard(
            timestamps_visible=rec.state == STATE_TIMES,
            gpu_actions=config.gpu_actions,
        ),
    )


def _timed_body(rec: TranscriptRecord, max_chars: int = 4096) -> str:
    """Блоки с таймкодами. Пересобирается из сегментов, текст не дублируется.

    `max_chars` is the budget for this block alone; `view_text` then trims the
    whole message, header included, to the Telegram limit.
    """
    if not rec.segments:
        return rec.text_html
    lines = [
        f"<code>[{fmt_duration(s.start)}]</code> {plain(s.text)}"
        for s in rec.segments
        if s.text.strip()
    ]
    out = "\n".join(lines)
    if len(out) > max_chars:
        cut = out.rfind("\n", 0, max_chars - 1)
        out = out[: cut if cut > 0 else max_chars - 1].rstrip() + "\n…"
    return out or rec.text_html


def view_text(rec: TranscriptRecord, config: Settings) -> str:
    """The message body for the view `rec.state` is in, guaranteed to fit.

    Every path that redraws a transcript (Times, More, Back, restore after an
    error) must go through here. Done by hand in four places, the header and
    the ``<code>`` tags were forgotten in the length check: a 10-minute
    recording produced 4126 characters, Telegram rejected the whole request,
    and the Timestamps button looked broken on exactly the long messages it
    is most useful for.
    """
    if rec.state == STATE_TIMES:
        body = _timed_body(rec, max_chars=config.max_message_chars)
        text = f"{texts_actions.TIMESTAMP_HEADER} · {fmt_duration(rec.duration)}\n\n{body}"
    else:
        text = rec.text_html
    return fit_escaped(text, config.max_message_chars)


def build_router() -> Router:
    router = Router(name="callbacks")

    @router.callback_query(kb.TranscriptAction.filter())
    async def on_transcript_action(
        cb: CallbackQuery,
        callback_data: kb.TranscriptAction,
        bot: Bot,
        storage: Storage,
        config: Settings,
        service: TranscriptionService,
        llm: TextGenerator,
        limiter: RateLimiter,
    ) -> None:
        await on_action(
            cb,
            callback_data,
            bot=bot,
            storage=storage,
            config=config,
            service=service,
            llm=llm,
            limiter=limiter,
        )

    return router
