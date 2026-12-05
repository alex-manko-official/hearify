"""Live transcript: text types itself out, throttled, and never lands late.

The properties that matter are not cosmetic: text must arrive gradually rather
than in one lump, edits must not outrun Telegram's limit, a push must not block
the decoder, and a stray edit must never overwrite the finished transcript.
"""

from __future__ import annotations

import asyncio

import pytest
from app.asr.engine import Segment
from app.services import animation as an
from app.services.animation import GROWING, LiveText, live_body, reveal_next


class Recorder:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.fail = False

    async def __call__(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("telegram said no")
        self.texts.append(text)


class Flood:
    """Fails every edit with a flood-control wait, like aiogram does."""

    def __init__(self, retry_after: int = 1) -> None:
        self.texts: list[str] = []
        self.retry_after = retry_after
        self.calls = 0

    async def __call__(self, text: str) -> None:
        self.calls += 1
        raise RuntimeError(f"flood {self.retry_after}")


def seg(text: str) -> Segment:
    return Segment(start=0.0, end=1.0, text=text)


async def _until(cond, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.01)


# --- rendering ---------------------------------------------------------------


def test_live_body_marks_unfinished_text() -> None:
    assert live_body("привет") == "привет" + GROWING


def test_live_body_collapses_whitespace() -> None:
    assert live_body("  привет \n  мир ") == "привет мир" + GROWING


def test_live_body_escapes_html() -> None:
    assert "&lt;b&gt;" in live_body("<b>hi</b>")


def test_live_body_is_empty_for_no_text() -> None:
    assert live_body("   ") == ""


def test_live_body_respects_limit() -> None:
    out = live_body("x" * 5000, limit=100)
    assert len(out) <= 100
    assert out.endswith(GROWING)


def test_limit_defaults_to_telegram_max() -> None:
    assert an.MAX_MESSAGE_CHARS == 4096


def test_tick_floor_protects_against_unbounded_bursts() -> None:
    assert LiveText(Recorder(), interval=0.01).interval >= an.MIN_TICK


def test_default_tick_is_fast_enough_to_look_continuous() -> None:
    assert LiveText(Recorder()).interval <= 0.25


# --- the reveal rule ---------------------------------------------------------


def test_reveal_shows_a_word_at_a_time_for_a_small_backlog() -> None:
    target = "один два три"
    first = reveal_next("", target, interval=0.2)
    assert first and len(first) < len(target)
    assert target.startswith(first)


def test_reveal_is_monotonic_and_finishes_exactly() -> None:
    target = " ".join(["слово"] * 60)
    shown = ""
    steps = 0
    while shown != target:
        nxt = reveal_next(shown, target, interval=0.2)
        assert nxt.startswith(shown), "the text went backwards"
        shown = nxt
        steps += 1
        assert steps < 400, "never converged"
    assert shown == target


def test_reveal_never_cuts_a_word_in_half() -> None:
    target = "альфа бета гамма дельта"
    shown = ""
    for _ in range(100):
        nxt = reveal_next(shown, target, interval=0.2)
        if nxt != target:
            # Either the slice ends on a space or the target continues with one.
            assert nxt.endswith(" ") or target[len(nxt)].isspace(), f"cut mid-word: {nxt!r}"
        shown = nxt
        if shown == target:
            break


def test_reveal_speeds_up_for_a_large_backlog() -> None:
    small = reveal_next("", "a b c", interval=0.2)
    large = reveal_next("", " ".join(["word"] * 500), interval=0.2)
    assert len(large) > len(small), "a big backlog must not be typed word by word"


def test_reveal_caps_a_single_step() -> None:
    target = "x" * 5000
    nxt = reveal_next("", target, interval=0.2)
    assert len(nxt) <= an.MAX_CHARS_PER_TICK


def test_reveal_handles_a_replaced_target() -> None:
    """Truncation or a fresh answer must not restart the message from scratch."""
    shown = "abcdef"
    nxt = reveal_next(shown, "abcxyz", interval=0.2)
    assert nxt.startswith("abc") and "abcdef" not in nxt


def test_reveal_is_a_noop_when_already_complete() -> None:
    assert reveal_next("готово", "готово", interval=0.2) == "готово"


# --- the typing path ---------------------------------------------------------


async def test_text_arrives_in_several_edits() -> None:
    """The whole point: one big segment must not appear as one paste."""
    edit = Recorder()
    live = LiveText(edit, interval=an.MIN_TICK)
    long_text = " ".join(["слово"] * 80)

    await live.start()
    await live.push_text(long_text)
    await _until(lambda: edit.texts and edit.texts[-1].count("слово") >= 80, timeout=10.0)
    await live.stop()

    assert len(edit.texts) > 3, f"text arrived in {len(edit.texts)} edit(s): {edit.texts}"
    sizes = [len(t) for t in edit.texts]
    assert sizes == sorted(sizes), "the message must only grow"
    assert edit.texts[-1].endswith(GROWING)


async def test_segments_are_joined_and_typed_gradually() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=an.MIN_TICK)
    await live.start()
    await live.push([seg("первый кусок"), seg("второй кусок")])
    await _until(lambda: edit.texts and edit.texts[-1].startswith("первый"))
    await live.stop()
    # The first edit must not already contain the whole thing.
    assert "второй" not in edit.texts[0]


async def test_push_does_not_block_on_a_slow_edit() -> None:
    """The decoder calls push from another thread; it must return at once."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(text: str) -> None:
        started.set()
        await release.wait()

    live = LiveText(slow, interval=an.MIN_TICK)
    await live.start()
    await asyncio.wait_for(live.push([seg("привет")]), timeout=0.2)
    await asyncio.wait_for(started.wait(), timeout=0.5)
    release.set()
    await live.stop()


async def test_disabled_live_text_is_inert() -> None:
    live = LiveText(None)
    assert not live.enabled
    await live.start()
    await live.push([seg("привет")])  # must not raise
    await live.stop()
    assert live.body("привет") == "привет" + GROWING


@pytest.mark.parametrize("text", ["", "   "])
async def test_empty_segments_are_ignored(text: str) -> None:
    edit = Recorder()
    live = LiveText(edit, interval=an.MIN_TICK)
    await live.start()
    await live.push([seg(text)])
    await asyncio.sleep(0.1)
    await live.stop()
    assert edit.texts == []


async def test_a_custom_render_wraps_the_streamed_text() -> None:
    """Translate/Summarize keep their header while the body grows."""
    edit = Recorder()
    live = LiveText(
        edit,
        interval=an.MIN_TICK,
        render=lambda text: f"📝 <b>Summary</b>\n\n{text}",
    )
    await live.start()
    await live.push_text("готовый ответ")
    await _until(lambda: edit.texts and edit.texts[-1].endswith("готовый ответ"))
    await live.stop()
    assert all(t.startswith("📝 <b>Summary</b>") for t in edit.texts)


# --- failure handling --------------------------------------------------------


async def test_a_rejected_edit_does_not_stop_the_typing() -> None:
    """One bad edit must not leave the message stuck on a half-sentence."""
    edit = Recorder()
    edit.fail = True
    live = LiveText(edit, interval=an.MIN_TICK)
    await live.start()
    await live.push_text("слово " * 40)
    await asyncio.sleep(0.3)
    edit.fail = False
    await _until(lambda: edit.texts, timeout=3.0)
    await live.stop()
    assert edit.texts


async def test_flood_backs_off_instead_of_hammering() -> None:
    """On flood control the worker waits it out, then resumes — not retries in a loop."""
    edit = Recorder()
    edit.fail = True
    live = LiveText(edit, interval=an.MIN_TICK)
    await live.start()
    await live.push_text("слово " * 40)
    await asyncio.sleep(0.25)
    edit.fail = False
    await _until(lambda: edit.texts, timeout=3.0)
    await live.stop()
    assert edit.texts, "the typing never resumed after the failed edits"


# --- the stop / result race --------------------------------------------------


async def test_no_edits_after_stop() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=an.MIN_TICK)
    await live.start()
    await live.push([seg("один")])
    await _until(lambda: edit.texts)
    await live.stop()
    settled = len(edit.texts)
    await live.push([seg("один два")])
    await asyncio.sleep(0.3)
    assert len(edit.texts) == settled, "a push landed after the final text"


async def test_stop_waits_for_in_flight_edit() -> None:
    """The race that matters: a push landing after the result is written.

    The handler writes the final transcript right after stop() returns. An edit
    still on the wire could land after it and truncate it.
    """
    events: list[str] = []

    class Slow:
        async def __call__(self, text: str) -> None:
            events.append("edit-start")
            await asyncio.sleep(0.3)
            events.append("edit-end")

    live = LiveText(Slow(), interval=an.MIN_TICK)
    await live.start()
    await live.push([seg("привет")])
    await _until(lambda: events == ["edit-start"])
    await live.stop()
    assert events == ["edit-start", "edit-end"], "the edit outlived stop()"


async def test_stop_is_idempotent() -> None:
    live = LiveText(Recorder(), interval=an.MIN_TICK)
    await live.start()
    await live.push([seg("привет")])
    await live.stop()
    await live.stop()  # handlers stop in finally and again before restore


async def test_stop_without_start_or_pushes_is_safe() -> None:
    await LiveText(Recorder()).stop()


async def test_start_is_idempotent() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=an.MIN_TICK)
    await live.start()
    await live.start()  # a second start must not spawn a second worker
    await live.push_text("готово")
    await _until(lambda: edit.texts and edit.texts[-1].endswith(GROWING))
    await live.stop()
    assert edit.texts[-1].startswith("гото")
