"""Callback layer: routing, access checks, edit targets, rerun."""

from __future__ import annotations

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, User
from app.asr.engine import Segment
from app.config import Settings
from app.handlers.callbacks import _target, _timed_body
from app.services import keyboards as kb
from app.services.limits import RateLimiter
from app.storage.db import Storage
from app.storage.transcripts import STATE_OK, STATE_TIMES, TranscriptRecord, message_key


def make_settings(**kw) -> Settings:
    base = {"BOT_TOKEN": "1:x"}
    base.update(kw)
    return Settings(**base)


class FakeBot(Bot):
    """Bot без сети: перехватывает вызовы Bot API и складывает их в списки."""

    def __init__(self) -> None:
        super().__init__(token="42:TEST")
        self.answers: list = []
        self.edits: list = []
        self.deletes: list = []

    async def __call__(self, method, request_timeout=None):
        name = type(method).__name__
        if name == "AnswerCallbackQuery":
            self.answers.append(method)
        elif name == "EditMessageText" or name == "EditMessageReplyMarkup":
            self.edits.append(method)
        elif name == "DeleteMessage":
            self.deletes.append(method)
        return True


@pytest.fixture
async def storage(tmp_path):
    st = Storage(tmp_path / "t.db")
    await st.open()
    yield st
    await st.close()


def guest_cb(
    data: str, inline_id: str = "inline-1", user_id: int = 42, bot: Bot | None = None
) -> CallbackQuery:
    cb = CallbackQuery(
        id="cb-1",
        from_user=User(id=user_id, is_bot=False, first_name="A"),
        chat_instance="ci",
        data=data,
        inline_message_id=inline_id,
    )
    return cb.as_(bot) if bot is not None else cb


def private_cb(data: str, user_id: int = 42, bot: Bot | None = None) -> CallbackQuery:
    msg = Message(
        message_id=7,
        date=1,
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=1, is_bot=True, first_name="bot"),
    )
    cb = CallbackQuery(
        id="cb-2",
        from_user=User(id=user_id, is_bot=False, first_name="A"),
        chat_instance="ci",
        data=data,
        message=msg,
    )
    return cb.as_(bot) if bot is not None else cb


def record(key: str = "inline-1", **kw) -> TranscriptRecord:
    base = {
        "key": key,
        "user_id": 42,
        "chat_id": 1,
        "file_id": "f",
        "language": "ru",
        "duration": 65.0,
        "text_html": "привет мир",
        "segments": [
            Segment(start=0.0, end=5.0, text="привет"),
            Segment(start=5.0, end=65.0, text="мир"),
        ],
        "state": "ok",
    }
    base.update(kw)
    return TranscriptRecord(**base)


class _NoLlm:
    """A model that fails loudly if anything actually calls it."""

    model_name = "none"

    async def warmup(self) -> None:
        return None

    async def generate(self, system: str, user: str) -> str:
        raise AssertionError("Back must never call the model")


class FakeService:
    """Подмена TranscriptionService: без скачивания и без модели."""

    def __init__(self, text: str = "новый текст", ok: bool = True) -> None:
        self.calls: list[dict] = []
        self._text = text
        self._ok = ok

    async def run(self, target, *, user_id, chat_id, language=None, on_partial=None):
        self.calls.append(
            {
                "file_id": target.file_id,
                "language": language,
                "user_id": user_id,
                "on_partial": on_partial,
            }
        )
        from app.services.transcribe import Result

        if not self._ok:
            return Result(ok=False, text="", detail="boom")
        if on_partial is not None:
            await on_partial([Segment(start=0, end=1, text=self._text)])
        return Result(
            ok=True,
            text=self._text,
            segments=[Segment(start=0, end=1, text=self._text)],
            language=language or "ru",
            duration=1.0,
        )


# --- target resolution (проверено в M1 на живом боте) ---


def test_target_guest_message() -> None:
    inline_id, chat_id, message_id = _target(guest_cb("t:times:times"))
    assert inline_id == "inline-1"
    assert chat_id is None
    assert message_id is None


def test_target_private_message() -> None:
    inline_id, chat_id, message_id = _target(private_cb("t:times:times"))
    assert inline_id is None
    assert chat_id == 42
    assert message_id == 7


# --- keyboard building ---


def test_keyboard_without_gpu_actions() -> None:
    markup = kb.main_keyboard(timestamps_visible=False, gpu_actions=False)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert any("Timestamps" in x for x in labels)
    assert any("Delete" in x for x in labels)
    assert not any("Translate" in x for x in labels)


def test_keyboard_with_gpu_actions() -> None:
    markup = kb.main_keyboard(timestamps_visible=False, gpu_actions=True)
    all_labels = [b.text for row in markup.inline_keyboard for b in row]
    assert any("Summarize" in x for x in all_labels)
    assert any("More" in x for x in all_labels)
    # Translate is a rare action now; it lives behind More.
    assert not any("Translate" in x for x in all_labels)


def test_main_keyboard_is_two_rows_plus_delete() -> None:
    """Five full-width rows pushed the transcript off a phone screen."""
    rows = kb.main_keyboard(timestamps_visible=False, gpu_actions=True).inline_keyboard
    assert len(rows) == 2, [len(r) for r in rows]
    assert len(rows[0]) == 2, "Summarize and More share the top row"
    assert len(rows[1]) == 1, "Delete gets its own row"


def test_more_holds_the_remaining_actions() -> None:
    """Everything not on the main keyboard must be reachable from More."""
    main = {
        b.text
        for row in kb.main_keyboard(timestamps_visible=False, gpu_actions=True).inline_keyboard
        for b in row
    }
    more = {
        b.text
        for row in kb.more_keyboard(timestamps_visible=False, gpu_actions=True).inline_keyboard
        for b in row
    }
    for expected in ("Translate", "Transcribe as", "Timestamps", "Back"):
        assert any(expected in x for x in more), f"{expected} is not in More"
        assert not any(expected in x for x in main), f"{expected} should not be on the main row"


def test_without_gpu_actions_the_toggle_takes_the_top_row() -> None:
    """No model means no Summarize: one lonely button would look broken."""
    rows = kb.main_keyboard(timestamps_visible=False, gpu_actions=False).inline_keyboard
    labels = [[b.text for b in row] for row in rows]
    assert any("Timestamps" in x for x in labels[0])
    assert any("More" in x for x in labels[0])
    assert "Delete" in labels[-1][0]


def test_delete_is_last_and_full_width() -> None:
    """Delete is destructive: it must not sit next to a button aimed at by mistake."""
    for gpu in (False, True):
        for rerun in (False, True):
            rows = kb.main_keyboard(
                timestamps_visible=False, gpu_actions=gpu, can_rerun=rerun
            ).inline_keyboard
            last = rows[-1]
            assert len(last) == 1, "Delete must own a full-width row"
            assert "Delete" in last[0].text
            # and it appears nowhere else
            where = [i for i, row in enumerate(rows) if any("Delete" in b.text for b in row)]
            assert where == [len(rows) - 1]


def test_delete_is_the_only_red_button() -> None:
    """Red means irreversible. Nothing else may borrow it."""
    red = []
    for markup in (
        kb.main_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.rerun_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.translate_keyboard(timestamps_visible=False),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.style == kb.STYLE_DANGER:
                    red.append(btn.text)
    assert red == ["🗑 Delete"]


def test_every_button_is_coloured() -> None:
    """No grey buttons left: a mixed keyboard reads as unfinished."""
    markups = [
        kb.main_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.main_keyboard(timestamps_visible=True, gpu_actions=True),
        kb.main_keyboard(timestamps_visible=False, gpu_actions=False, can_rerun=False),
        kb.rerun_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.translate_keyboard(timestamps_visible=False),
    ]
    for markup in markups:
        for row in markup.inline_keyboard:
            for btn in row:
                assert btn.style is not None, f"{btn.text} is uncoloured"


def test_green_marks_actions_that_produce_a_result() -> None:
    """Green = press it and you get something back. Blue stays for navigation."""
    green_expected = ("Summarize", "Timestamps", "Plain text", "Transcribe as")
    for markup in (
        kb.main_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.main_keyboard(timestamps_visible=True, gpu_actions=False),
        kb.more_keyboard(timestamps_visible=False, gpu_actions=True),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                should_be_green = any(name in btn.text for name in green_expected)
                if should_be_green:
                    assert btn.style == kb.STYLE_SUCCESS, f"{btn.text} should be green"


def test_blue_is_only_navigation() -> None:
    """Only More and Back navigate; nothing that produces text is blue."""
    for markup in (
        kb.main_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.more_keyboard(timestamps_visible=False, gpu_actions=True),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.style == kb.STYLE_PRIMARY:
                    assert btn.text in ("⋯ More", "← Back"), f"{btn.text} should not be blue"


def test_translate_language_choice_is_green() -> None:
    """Picking a language is the step that produces the result, so it reads as go."""
    for row in kb.translate_keyboard(timestamps_visible=False).inline_keyboard:
        for btn in row:
            if "Back" in btn.text:
                assert btn.style == kb.STYLE_PRIMARY
            else:
                assert btn.style == kb.STYLE_SUCCESS


def test_button_styles_are_ones_telegram_accepts() -> None:
    """An unknown style is rejected by the Bot API, so pin the allowed values."""
    allowed = {"danger", "success", "primary", None}
    for markup in (
        kb.main_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.rerun_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.translate_keyboard(timestamps_visible=False),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                assert btn.style in allowed, f"{btn.text}: bad style {btn.style!r}"


def test_keyboard_switches_timestamps_label() -> None:
    shown = kb.main_keyboard(timestamps_visible=True, gpu_actions=False)
    hidden = kb.main_keyboard(timestamps_visible=False, gpu_actions=False)
    labels_shown = [b.text for row in shown.inline_keyboard for b in row]
    labels_hidden = [b.text for row in hidden.inline_keyboard for b in row]
    assert "📄 Plain text" in labels_shown
    assert "⏱ Timestamps" in labels_hidden


def test_keyboard_can_hide_rerun() -> None:
    markup = kb.main_keyboard(timestamps_visible=False, gpu_actions=False, can_rerun=False)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert not any("Transcribe as" in x for x in labels)


def test_rerun_keyboard_has_three_languages_and_back() -> None:
    markup = kb.rerun_keyboard(timestamps_visible=False, gpu_actions=False)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert "🇷🇺 RU" in labels
    assert "🇬🇧 EN" in labels
    assert "🌍 Auto" in labels
    assert any("Back" in x for x in labels)


def test_every_button_callback_data_parses() -> None:
    markups = [
        kb.main_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.main_keyboard(timestamps_visible=True, gpu_actions=False),
        kb.rerun_keyboard(timestamps_visible=False, gpu_actions=False),
        kb.translate_keyboard(timestamps_visible=False),
    ]
    for markup in markups:
        for row in markup.inline_keyboard:
            for btn in row:
                parsed = kb.TranscriptAction.unpack(btn.callback_data)
                assert parsed.action


def _back_button(markup) -> kb.TranscriptAction:
    backs = [
        kb.TranscriptAction.unpack(btn.callback_data)
        for row in markup.inline_keyboard
        for btn in row
        if "Back" in btn.text
    ]
    assert len(backs) == 1, "every submenu needs exactly one Back button"
    return backs[0]


def test_back_in_rerun_menu_is_a_pure_return() -> None:
    """Back used to send ACTION_TIMES, which flipped the view instead of returning.

    The user pressed Back to leave a submenu and got a different rendering of the
    transcript, needing a second press to get back. Both submenus must send BACK.
    """
    for markup in (
        kb.rerun_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.translate_keyboard(timestamps_visible=False),
    ):
        assert _back_button(markup).action == kb.ACTION_BACK
        assert _back_button(markup).arg == ""


def test_callback_data_roundtrip() -> None:
    packed = kb.TranscriptAction(action=kb.ACTION_RERUN, arg="en").pack()
    parsed = kb.TranscriptAction.unpack(packed)
    assert parsed.action == kb.ACTION_RERUN
    assert parsed.arg == "en"


# --- timed body ---


def test_timed_body_has_timestamps() -> None:
    body = _timed_body(record())
    assert "[0:00]" in body
    assert "[0:05]" in body
    assert "привет" in body


def test_timed_body_escapes_html() -> None:
    body = _timed_body(record(segments=[Segment(start=0, end=1, text="<b>&x")]))
    assert "&lt;b&gt;" in body
    assert "&amp;" in body


def test_timed_body_falls_back_without_segments() -> None:
    body = _timed_body(record(segments=[], text_html="<b>жирный</b>"))
    assert body == "<b>жирный</b>"  # уже экранированный HTML, не экранируем повторно


def test_timed_body_truncates() -> None:
    segs = [Segment(start=i, end=i + 1, text="x" * 50) for i in range(200)]
    body = _timed_body(record(segments=segs), max_chars=500)
    assert len(body) <= 520
    assert body.endswith("…")


# --- storage access checks ---


async def test_record_owned_by_other_user_is_detectable(storage) -> None:
    await storage.transcripts.save(record(user_id=999))
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.user_id != 42


async def test_missing_record_returns_none(storage) -> None:
    assert await storage.transcripts.get("inline-1") is None


async def test_private_message_record_lookup(storage) -> None:
    key = message_key(42, 7)
    await storage.transcripts.save(record(key=key))
    got = await storage.transcripts.get(key)
    assert got is not None
    assert got.text_html == "привет мир"


# --- rerun action ---


@pytest.mark.parametrize("language", ["ru", "en", "auto"])
async def test_rerun_passes_language_and_updates_record(storage, language) -> None:
    from app.handlers.callbacks import _do_rerun

    await storage.transcripts.save(record())
    service = FakeService(text="перераспознано")
    bot = FakeBot()
    cb = guest_cb(f"t:rerun:{language}", bot=bot)
    await _do_rerun(
        cb,
        bot,
        record(),
        "inline-1",
        storage,
        service,
        make_settings(),
        language=language,
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )

    assert service.calls[0]["language"] == language
    assert service.calls[0]["file_id"] == "f"
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.text_html == "перераспознано"
    assert got.language == language
    assert got.state == "ok"
    assert bot.edits[-1].text == "перераспознано"


async def test_rerun_without_file_id_is_refused(storage) -> None:
    from app.handlers.callbacks import _do_rerun

    await storage.transcripts.save(record(file_id=None))
    service = FakeService()

    bot = FakeBot()
    cb = guest_cb("t:rerun:en", bot=bot)
    await _do_rerun(
        cb,
        bot,
        record(file_id=None),
        "inline-1",
        storage,
        service,
        make_settings(),
        language="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert service.calls == []
    assert bot.edits == []
    assert "no longer available" in bot.answers[-1].text


async def test_rerun_failure_keeps_old_text(storage) -> None:
    from app.handlers.callbacks import _do_rerun

    await storage.transcripts.save(record())
    service = FakeService(ok=False)

    bot = FakeBot()
    await _do_rerun(
        guest_cb("t:rerun:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        service,
        make_settings(),
        language="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.text_html == "привет мир"  # старый результат не затёрт
    assert "Re-run failed" in bot.answers[-1].text


# --- times state persists ---


async def test_times_action_sets_state(storage) -> None:
    from app.handlers.callbacks import _do_times

    await storage.transcripts.save(record())
    rec = await storage.transcripts.get("inline-1")
    assert rec is not None

    bot = FakeBot()
    await _do_times(
        private_cb("t:times:times", bot=bot),
        bot,
        rec,
        make_settings(),
        key="inline-1",
        storage=storage,
        want_times=True,
    )
    assert rec.state == STATE_TIMES
    assert "[0:00]" in bot.edits[-1].text
    # The state must reach SQLite: More/Back rebuild from the stored record.
    stored = await storage.transcripts.get("inline-1")
    assert stored is not None
    assert stored.state == STATE_TIMES


async def test_back_returns_without_changing_the_view(storage) -> None:
    """Back from a submenu must not toggle timestamps or touch the stored text."""
    import inspect

    from app.handlers.callbacks import on_action

    await storage.transcripts.save(record(state=STATE_OK))
    bot = FakeBot()
    settings = make_settings()
    await on_action(
        guest_cb("t:back:", bot=bot),
        kb.TranscriptAction(action=kb.ACTION_BACK),
        bot=bot,
        storage=storage,
        config=settings,
        service=FakeService(),
        # Back never reaches the model; a stub that explodes proves it.
        llm=_NoLlm(),
        limiter=RateLimiter(storage, settings),
    )
    assert bot.edits, "Back should rewrite the message"
    assert "[0:00]" not in bot.edits[-1].text  # view was plain, stays plain
    assert "привет" in bot.edits[-1].text
    got = await storage.transcripts.get("inline-1")
    assert got is not None and got.state == STATE_OK
    assert inspect.iscoroutinefunction(on_action)


def test_fake_service_matches_real_signature() -> None:
    """FakeService должен повторять сигнатуру TranscriptionService.run."""
    import inspect

    from app.services.transcribe import TranscriptionService

    real = inspect.signature(TranscriptionService.run)
    fake = inspect.signature(FakeService.run)
    assert set(real.parameters) - {"self"} == set(fake.parameters) - {"self"}
