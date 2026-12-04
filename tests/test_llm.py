"""Daily quotas and the LLM actions (translate / summarize)."""

from __future__ import annotations

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, User
from app.asr.engine import Segment
from app.config import Settings
from app.handlers.callbacks import _do_llm, _target
from app.llm.engine import LlmTimeout, LlmUnavailable
from app.services import keyboards as kb
from app.services.limits import RateLimiter
from app.storage.db import Storage
from app.storage.transcripts import TranscriptRecord

DAY = 24 * 3600


def make_settings(**kw) -> Settings:
    base = {"BOT_TOKEN": "1:x"}
    base.update(kw)
    return Settings(**base)


class FakeBot(Bot):
    """Bot without network: records API calls instead of sending them."""

    def __init__(self) -> None:
        super().__init__(token="42:TEST")
        self.answers: list = []
        self.edits: list = []

    async def __call__(self, method, request_timeout=None):
        name = type(method).__name__
        if name == "AnswerCallbackQuery":
            self.answers.append(method)
        elif name in {"EditMessageText", "EditMessageReplyMarkup"}:
            self.edits.append(method)
        return True


class FakeLlm:
    def __init__(self, answer: str = "переведено", raises: Exception | None = None):
        self.answer = answer
        self.raises = raises
        self.calls: list[tuple[str, str]] = []

    @property
    def model_name(self) -> str:
        return "fake-llm"

    async def warmup(self) -> None:
        return None

    async def generate(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if self.raises is not None:
            raise self.raises
        return self.answer


@pytest.fixture
async def storage(tmp_path):
    st = Storage(tmp_path / "t.db")
    await st.open()
    yield st
    await st.close()


def guest_cb(data: str, inline_id: str = "inline-1", user_id: int = 42, bot=None):
    cb = CallbackQuery(
        id="cb-1",
        from_user=User(id=user_id, is_bot=False, first_name="A"),
        chat_instance="ci",
        data=data,
        inline_message_id=inline_id,
    )
    return cb.as_(bot) if bot is not None else cb


def private_cb(data: str, user_id: int = 42, bot=None):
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
        "duration": 30.0,
        "text_html": "привет <b>мир</b>",
        "segments": [Segment(start=0.0, end=30.0, text="привет мир")],
        "state": "ok",
    }
    base.update(kw)
    return TranscriptRecord(**base)


# ------------------------------------------------------------------ keyboards


def test_translate_keyboard_has_both_languages() -> None:
    markup = kb.translate_keyboard(timestamps_visible=False)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert any("English" in x for x in labels)
    assert any("Russian" in x for x in labels)
    assert any("Back" in x for x in labels)


def test_translate_language_payload_parses() -> None:
    markup = kb.translate_keyboard(timestamps_visible=False)
    langs = []
    for row in markup.inline_keyboard:
        for btn in row:
            data = kb.TranscriptAction.unpack(btn.callback_data)
            if data.action == kb.ACTION_TRANSLATE:
                langs.append(data.arg)
    assert langs == ["en", "ru"]


# -------------------------------------------------------------------- quotas


async def test_daily_transcribe_quota_blocks_after_limit(storage) -> None:
    settings = make_settings(DAILY_TRANSCRIBE_LIMIT=2)
    limiter = RateLimiter(storage, settings)

    assert (await limiter.acquire_daily(42))[0] is True
    await storage.log_usage(
        user_id=42, chat_id=1, duration=1, asr_ms=1, chars=1, status="ok", model="m"
    )
    assert (await limiter.acquire_daily(42))[0] is True
    await storage.log_usage(
        user_id=42, chat_id=1, duration=1, asr_ms=1, chars=1, status="ok", model="m"
    )

    allowed, reason = await limiter.acquire_daily(42)
    assert allowed is False
    assert "2 transcriptions" in reason


async def test_admin_has_no_daily_transcribe_limit(storage) -> None:
    settings = make_settings(DAILY_TRANSCRIBE_LIMIT=1, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)

    for _ in range(5):
        await storage.log_usage(
            user_id=42, chat_id=1, duration=1, asr_ms=1, chars=1, status="ok", model="m"
        )
    allowed, reason = await limiter.acquire_daily(42)
    assert allowed is True
    assert reason is None


async def test_daily_llm_quota_counts_only_ok(storage) -> None:
    settings = make_settings(DAILY_LLM_LIMIT=2)
    limiter = RateLimiter(storage, settings)

    await limiter.record_llm(42, "translate", ok=True)
    await limiter.record_llm(42, "translate", ok=False)  # failure must not count
    assert (await limiter.acquire_llm(42, "translate"))[0] is True

    await limiter.record_llm(42, "summarize", ok=True)
    allowed, reason = await limiter.acquire_llm(42, "summarize")
    assert allowed is False
    assert "2 translations and summaries" in reason


async def test_admin_has_no_llm_limit(storage) -> None:
    settings = make_settings(DAILY_LLM_LIMIT=1, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)

    for _ in range(6):
        await limiter.record_llm(42, "translate", ok=True)
    assert (await limiter.acquire_llm(42, "translate"))[0] is True


async def test_quota_is_per_user(storage) -> None:
    settings = make_settings(DAILY_LLM_LIMIT=1)
    limiter = RateLimiter(storage, settings)
    await limiter.record_llm(1, "translate", ok=True)

    assert (await limiter.acquire_llm(1, "translate"))[0] is False
    assert (await limiter.acquire_llm(2, "translate"))[0] is True


# ------------------------------------------------------------------ llm calls


async def test_translate_sends_plain_text_and_shows_result(storage) -> None:
    settings = make_settings(GPU_ACTIONS=True, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    llm = FakeLlm(answer="hello <world>")
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:translate:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )

    system, user = llm.calls[0]
    assert "Translate" in system
    # The stored text is HTML-escaped; the model must receive the real characters.
    assert "&lt;" not in user
    assert "&amp;" not in user
    assert "привет" in user

    final = bot.edits[-1].text
    assert "Translated to English" in final
    assert "hello &lt;world&gt;" in final  # re-escaped for HTML parse mode


async def test_translate_to_russian_switches_prompt(storage) -> None:
    settings = make_settings(GPU_ACTIONS=True, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    llm = FakeLlm(answer="привет")

    await _do_llm(
        guest_cb("t:translate:ru", bot=FakeBot()),
        FakeBot(),
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="ru",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    system, _ = llm.calls[0]
    assert "into Russian" in system


async def test_summarize_uses_summary_prompt(storage) -> None:
    settings = make_settings(GPU_ACTIONS=True, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    llm = FakeLlm(answer="1. первое\n2. второе")
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:summarize:", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_SUMMARIZE,
        arg="",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    system, _ = llm.calls[0]
    assert "summarize" in system.lower()
    assert "Summary" in bot.edits[-1].text
    # The model answered with a numbered list; the handler must flatten it.
    assert "1." not in bot.edits[-1].text
    assert "первое второе" in bot.edits[-1].text


async def test_translate_keeps_the_model_output_verbatim(storage) -> None:
    """Prose flattening is a summarize rule; a translation is passed through."""
    settings = make_settings(GPU_ACTIONS=True, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    llm = FakeLlm(answer="1. first line\n2. second line")
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:translate:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert "1. first line" in bot.edits[-1].text


async def test_quota_exhausted_does_not_call_model(storage) -> None:
    settings = make_settings(DAILY_LLM_LIMIT=1)
    limiter = RateLimiter(storage, settings)
    await limiter.record_llm(42, "translate", ok=True)
    llm = FakeLlm()
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:translate:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert llm.calls == []
    assert "Daily limit" in bot.answers[-1].text


async def test_unavailable_llm_restores_original(storage) -> None:
    settings = make_settings(GPU_ACTIONS=False, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    llm = FakeLlm(raises=LlmUnavailable("no model"))
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:translate:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert bot.edits[-1].text == record().text_html  # original is back
    assert "not available" in bot.answers[-1].text


async def test_timeout_restores_original_and_does_not_count(storage) -> None:
    settings = make_settings(GPU_ACTIONS=True, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    llm = FakeLlm(raises=LlmTimeout("slow"))
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:translate:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert bot.edits[-1].text == record().text_html
    assert await storage.count_llm_since(42, 0) == 0  # failure not counted


async def test_empty_answer_is_treated_as_failure(storage) -> None:
    settings = make_settings(GPU_ACTIONS=True, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    llm = FakeLlm(answer="   ")
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:summarize:", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        llm,
        limiter,
        action=kb.ACTION_SUMMARIZE,
        arg="",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert bot.edits[-1].text == record().text_html
    assert await storage.count_llm_since(42, 0) == 0


async def test_successful_call_is_counted_once(storage) -> None:
    settings = make_settings(GPU_ACTIONS=True, ADMIN_USER_IDS="42")
    limiter = RateLimiter(storage, settings)
    bot = FakeBot()

    await _do_llm(
        guest_cb("t:translate:en", bot=bot),
        bot,
        record(),
        "inline-1",
        storage,
        settings,
        FakeLlm(),
        limiter,
        action=kb.ACTION_TRANSLATE,
        arg="en",
        inline_id="inline-1",
        chat_id=None,
        message_id=None,
    )
    assert await storage.count_llm_since(42, 0) == 1


def test_null_llm_raises_unavailable() -> None:
    import asyncio

    from app.llm.engine import NullLlm

    with pytest.raises(LlmUnavailable):
        asyncio.run(NullLlm().generate("s", "u"))


def test_build_llm_returns_null_when_disabled() -> None:
    from app.llm.engine import NullLlm, build_llm

    assert isinstance(build_llm(make_settings(GPU_ACTIONS=False)), NullLlm)


def test_chatml_template_shape() -> None:
    from app.llm.engine import QwenEngine

    engine = QwenEngine("x", max_tokens=8, timeout_seconds=5)
    prompt = engine._chatml("SYS", "USER")
    assert prompt.startswith("<|im_start|>system\nSYS<|im_end|>")
    assert prompt.endswith("<|im_start|>assistant\n")


def test_target_resolution_still_works() -> None:
    assert _target(guest_cb("t:translate:en"))[0] == "inline-1"
    assert _target(private_cb("t:translate:en"))[1] == 42
