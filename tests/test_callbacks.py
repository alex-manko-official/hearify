"""Callback layer: routing, access checks, edit targets, rerun."""

from __future__ import annotations

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Chat, Message, User
from app.asr.engine import Segment
from app.config import Settings
from app.handlers.callbacks import _target, _timed_body, on_action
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


class _BrokenLlm:
    """A model that is configured but cannot answer, like a missing GPU."""

    model_name = "broken"

    async def warmup(self) -> None:
        return None

    async def generate(self, system: str, user: str, *, on_token=None) -> str:
        from app.llm.engine import LlmUnavailable

        raise LlmUnavailable("no gpu")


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


def test_more_exists_even_when_rerun_is_hidden() -> None:
    """`can_rerun=False` used to remove More too, stranding Timestamps and Translate.

    The main row had only Summarize and Delete, and there was no road to the
    submenu, so the view toggle became unreachable.
    """
    rows = kb.main_keyboard(
        timestamps_visible=False, gpu_actions=True, can_rerun=False
    ).inline_keyboard
    labels = {b.text for row in rows for b in row}
    assert any("More" in x for x in labels)
    more = {
        b.text
        for row in kb.more_keyboard(
            timestamps_visible=False, gpu_actions=True, can_rerun=False
        ).inline_keyboard
        for b in row
    }
    assert any("Timestamps" in x for x in more)


def test_delete_is_last_and_full_width() -> None:
    """Delete is destructive: it must not sit next to a button aimed at by mistake."""
    for gpu in (False, True):
        for rerun in (False, True):
            rows = kb.main_keyboard(
                timestamps_visible=False, gpu_actions=gpu, can_rerun=rerun
            ).inline_keyboard
            matching = [row for row in rows if any("Delete" in b.text for b in row)]
            assert len(matching) == 1, "Delete must appear exactly once"
            last = rows[-1]
            assert len(last) == 1, "Delete must own a full-width row"
            assert "Delete" in last[0].text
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


def test_colour_marks_only_the_three_meanings() -> None:
    """Green = the main action, blue = navigation, red = irreversible.

    Everything else is a plain button on purpose: the actions inside `More` are
    alternatives of equal weight, and colouring all of them read as a traffic
    light rather than a hint.
    """
    markups = [
        kb.main_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.main_keyboard(timestamps_visible=True, gpu_actions=True),
        kb.main_keyboard(timestamps_visible=False, gpu_actions=False),
        kb.more_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.rerun_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.translate_keyboard(timestamps_visible=False),
    ]
    coloured = set()
    for markup in markups:
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.style is not None:
                    coloured.add((btn.text, btn.style))
    assert coloured == {
        ("📝 Summarize", kb.STYLE_SUCCESS),
        ("⋯ More", kb.STYLE_PRIMARY),
        ("← Back", kb.STYLE_PRIMARY),
        ("🗑 Delete", kb.STYLE_DANGER),
    }


def test_more_actions_are_plain_buttons() -> None:
    """Timestamps, Translate and Transcribe as are ordinary buttons."""
    for label in ("Timestamps", "Translate", "Transcribe as"):
        seen = False
        for markup in (
            kb.main_keyboard(timestamps_visible=False, gpu_actions=False),
            kb.more_keyboard(timestamps_visible=False, gpu_actions=True),
        ):
            for row in markup.inline_keyboard:
                for btn in row:
                    if label in btn.text:
                        seen = True
                        assert btn.style is None, f"{btn.text} should be plain"
        assert seen, f"{label} is missing from the keyboards"


def test_timestamps_toggle_stays_plain_in_both_states() -> None:
    for visible in (False, True):
        for markup in (
            kb.main_keyboard(timestamps_visible=visible, gpu_actions=False),
            kb.more_keyboard(timestamps_visible=visible, gpu_actions=True),
        ):
            for row in markup.inline_keyboard:
                for btn in row:
                    if "Timestamps" in btn.text or "Plain text" in btn.text:
                        assert btn.style is None


def test_language_choices_are_plain() -> None:
    """A pick-list is not a call to action; only Back is coloured."""
    for markup in (
        kb.rerun_keyboard(timestamps_visible=False, gpu_actions=True),
        kb.translate_keyboard(timestamps_visible=False),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                if "Back" in btn.text:
                    assert btn.style == kb.STYLE_PRIMARY
                else:
                    assert btn.style is None, f"{btn.text} should be plain"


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


# --- the rendered view must fit one Telegram message ---


@pytest.mark.parametrize("size", [3900, 4050, 4090, 4096])
def test_long_timestamps_view_fits_telegram_limit(size: int) -> None:
    """A 10-minute recording used to make Timestamps fail outright.

    `_timed_body` trimmed its body to 4096, but the header and the `<code>`
    tags were added afterwards, so the message reached 4126 characters and
    Telegram rejected the whole request. The button then looked broken on
    exactly the long messages where timestamps matter most.
    """
    from app.handlers.callbacks import view_text

    segs = [Segment(start=0.0, end=4.0, text="я" * size)]
    rec = record(duration=600.0, state=STATE_TIMES, segments=segs, text_html="я" * size)
    text = view_text(rec, make_settings())
    assert len(text) <= 4096
    assert text.startswith("⏱")


def test_plain_view_is_also_capped() -> None:
    """The plain branch is passed through untouched, so it needs the cap too."""
    from app.handlers.callbacks import view_text

    rec = record(text_html="я" * 5000, duration=600.0)
    assert len(view_text(rec, make_settings())) <= 4096


def test_view_text_follows_the_configured_limit() -> None:
    from app.handlers.callbacks import view_text

    rec = record(text_html="я" * 500, duration=10.0)
    text = view_text(rec, make_settings(MAX_MESSAGE_CHARS=100))
    assert len(text) <= 100


async def test_failure_notice_survives_a_full_length_transcript(storage) -> None:
    """A 4096-char transcript must not swallow the reason it failed."""
    from app.handlers.callbacks import _do_llm

    settings = make_settings(GPU_ACTIONS=True)
    limiter = RateLimiter(storage, settings)
    bot = FakeBot()
    rec = record(text_html="я" * 4080)

    await _do_llm(
        guest_cb("t:translate:en", bot=bot),
        bot,
        rec,
        "inline-1",
        storage,
        settings,
        _BrokenLlm(),
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    final = [e for e in bot.edits if type(e).__name__ == "EditMessageText"][-1]
    assert len(final.text) <= 4096
    assert "not available" in final.text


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
        RateLimiter(storage, make_settings()),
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
        RateLimiter(storage, make_settings()),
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
        RateLimiter(storage, make_settings()),
        language="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    got = await storage.transcripts.get("inline-1")
    assert got is not None
    assert got.text_html == "привет мир"  # старый результат не затёрт
    assert "Re-run failed" in bot.edits[-1].text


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


# --- delete forgets the transcript ---


async def test_delete_removes_the_stored_transcript(storage) -> None:
    """The button said "deleted" while the text stayed in SQLite until the TTL."""
    from app.handlers.callbacks import on_action

    await storage.transcripts.save(record())
    bot = FakeBot()
    settings = make_settings()
    await on_action(
        guest_cb("t:delete:", bot=bot),
        kb.TranscriptAction(action=kb.ACTION_DELETE),
        bot=bot,
        storage=storage,
        config=settings,
        service=FakeService(),
        llm=_NoLlm(),
        limiter=RateLimiter(storage, settings),
    )
    assert await storage.transcripts.get("inline-1") is None
    assert bot.edits[-1].text.startswith("🗑")


async def test_delete_in_private_chat_also_forgets(storage) -> None:
    from app.handlers.callbacks import on_action

    key = message_key(42, 7)
    await storage.transcripts.save(record(key=key))
    bot = FakeBot()
    settings = make_settings()
    await on_action(
        private_cb("t:delete:", bot=bot),
        kb.TranscriptAction(action=kb.ACTION_DELETE),
        bot=bot,
        storage=storage,
        config=settings,
        service=FakeService(),
        llm=_NoLlm(),
        limiter=RateLimiter(storage, settings),
    )
    assert await storage.transcripts.get(key) is None
    assert bot.deletes, "the message itself is removed in a private chat"


# --- re-run respects the burst limit ---


async def test_rerun_is_refused_when_the_burst_limit_is_hit(storage) -> None:
    """Re-running the same audio is GPU work and used to bypass the limiter."""
    from app.handlers.callbacks import _do_rerun

    await storage.transcripts.save(record())
    settings = make_settings(RATE_PER_USER_MINUTE=1, RATE_PER_USER_HOUR=100)
    limiter = RateLimiter(storage, settings)
    # One transcription already used the minute's single slot.
    await storage.log_usage(
        user_id=42, chat_id=1, duration=1, asr_ms=1, chars=1, status="ok", model="m"
    )

    service = FakeService()
    bot = FakeBot()
    await _do_rerun(
        guest_cb("t:rerun:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        service,
        settings,
        limiter,
        language="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert service.calls == [], "the model must not run when the limit is hit"
    assert "Too many re-runs" in (bot.answers[-1].text or "")


class StrictBot(FakeBot):
    """A bot that rejects a second answer for the same callback, like Telegram.

    A real second answer is a 400; with a permissive fake it passed silently and
    the bug (no alert ever shown) stayed invisible.
    """

    def __init__(self) -> None:
        super().__init__()
        self._answered: set[str] = set()
        self.second_answers = 0

    async def __call__(self, method, request_timeout=None):
        if type(method).__name__ == "AnswerCallbackQuery":
            if method.callback_query_id in self._answered:
                self.second_answers += 1
                raise TelegramBadRequest(
                    method=method,
                    message="Bad Request: query is too old or query ID is invalid",
                )
            self._answered.add(method.callback_query_id)
        return await super().__call__(method, request_timeout=request_timeout)


async def test_failed_llm_never_answers_the_callback_twice(storage) -> None:
    """`busy` was answered before the model ran, so a failure alert was a second
    answer: Telegram rejected it and the reason never reached the user."""
    from app.llm.engine import LlmUnavailable

    settings = make_settings(GPU_ACTIONS=True)
    limiter = RateLimiter(storage, settings)
    bot = StrictBot()
    await storage.transcripts.save(record())

    class Dying:
        model_name = "dying"

        async def warmup(self) -> None:
            return None

        async def generate(self, system, user, *, on_token=None):
            raise LlmUnavailable("no gpu")

    await on_action(
        guest_cb("t:translate:en", bot=bot),
        kb.TranscriptAction(action=kb.ACTION_TRANSLATE, arg="en"),
        bot=bot,
        storage=storage,
        config=settings,
        service=FakeService(),
        llm=Dying(),
        limiter=limiter,
    )
    assert bot.second_answers == 0
    final = [e for e in bot.edits if type(e).__name__ == "EditMessageText"][-1]
    assert "not available" in final.text
