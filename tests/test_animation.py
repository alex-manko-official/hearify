"""Live transcript: text fills the message, throttled, and never lands late.

The properties that matter are not cosmetic: an edit must not outrun Telegram's
rate limit, a push must not block the decoder, a stray push must never overwrite
the finished transcript, and a rejected edit must never break the reply.
"""

from __future__ import annotations

import asyncio

import pytest
from app.asr.engine import Segment
from app.services import animation as an
from app.services.animation import GROWING, LiveText, live_body


class Recorder:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.fail = False

    async def __call__(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("telegram said no")
        self.texts.append(text)


def seg(text: str) -> Segment:
    return Segment(start=0.0, end=1.0, text=text)


async def _until(cond, timeout: float = 2.0) -> None:
    """Wait for the background worker to catch up with a push."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the live-text worker never sent the edit")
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


def test_placeholder_is_the_busy_text() -> None:
    assert LiveText(Recorder(), start_text="🎤 Transcribing…").placeholder() == "🎤 Transcribing…"


def test_interval_floor_protects_against_flood_limits() -> None:
    assert LiveText(Recorder(), interval=0.01)._interval >= 0.5


def test_limit_defaults_to_telegram_max() -> None:
    assert an.MAX_MESSAGE_CHARS == 4096


# --- the push path -----------------------------------------------------------


async def test_push_sends_full_text() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push([seg("привет"), seg("мир")])
    await _until(lambda: edit.texts)
    await live.stop()
    assert edit.texts == ["привет мир" + GROWING]


async def test_push_is_noop_when_disabled() -> None:
    live = LiveText(None)
    assert not live.enabled
    await live.start()
    await live.push([seg("привет")])  # must not raise
    await live.stop()
    assert live.body("привет") == "привет" + GROWING


@pytest.mark.parametrize("text", ["", "   "])
async def test_empty_segments_are_ignored(text: str) -> None:
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push([seg(text)])
    await live.stop()
    assert edit.texts == []


async def test_push_text_sends_pre_rendered_body() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push_text("📝 Summary\n\nготово")
    await _until(lambda: edit.texts)
    await live.stop()
    assert edit.texts == ["📝 Summary\n\nготово"]


async def test_push_does_not_block_on_a_slow_edit() -> None:
    """The decoder calls push from another thread; it must return at once."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(text: str) -> None:
        started.set()
        await release.wait()

    live = LiveText(slow, interval=0.5)
    await live.start()
    await asyncio.wait_for(live.push([seg("привет")]), timeout=0.2)
    await asyncio.wait_for(started.wait(), timeout=0.5)
    # The edit is still on the wire, and push already returned.
    release.set()
    await live.stop()


# --- throttling --------------------------------------------------------------


async def test_duplicate_body_is_not_resent() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push([seg("привет")])
    await _until(lambda: edit.texts)
    await live.push([seg("привет")])
    await live.stop()
    assert len(edit.texts) == 1


async def test_second_push_inside_interval_is_throttled() -> None:
    """Telegram allows ~1 edit/s; a burst of segments must not flood it."""
    edit = Recorder()
    live = LiveText(edit, interval=1.0)
    await live.start()
    await live.push([seg("один")])
    while not edit.texts:  # the first edit is sent without waiting
        await asyncio.sleep(0.01)
    await live.push([seg("один два")])
    assert len(edit.texts) == 1
    await live.stop()
    # stop() drops the parked push: the caller writes the final text next.
    assert len(edit.texts) == 1


async def test_parked_push_is_delivered_after_the_interval() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=0.6)
    await live.start()
    await live.push_text("один")
    while not edit.texts:
        await asyncio.sleep(0.01)
    await live.push_text("один-два")
    await asyncio.sleep(0.8)
    assert edit.texts[-1] == "один-два"
    await live.stop()


async def test_bursts_collapse_into_the_newest_text() -> None:
    """Only the latest text matters; the intermediate frames are wasted edits."""
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push_text("a")
    while not edit.texts:
        await asyncio.sleep(0.01)
    for text in ("ab", "abc", "abcd", "abcde"):
        await live.push_text(text)
    await asyncio.sleep(0.7)
    assert edit.texts[0] == "a"
    assert edit.texts[-1] == "abcde"
    assert len(edit.texts) == 2
    await live.stop()


async def test_a_chatty_decoder_never_starves_the_message() -> None:
    """Text arriving during the wait must not push the send further out.

    The deadline is fixed when the push is parked. If it were recomputed per
    push, a segment every 0.1 s with a 0.5 s interval would mean no edit at all.
    """
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push_text("0")
    while not edit.texts:
        await asyncio.sleep(0.01)
    for i in range(1, 12):
        await live.push_text("x" * i)
        await asyncio.sleep(0.1)
    assert len(edit.texts) >= 2, f"the message never updated: {edit.texts}"
    await live.stop()


# --- failure -----------------------------------------------------------------


async def test_failing_edit_does_not_raise_and_does_not_kill_the_worker() -> None:
    edit = Recorder()
    edit.fail = True
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push_text("первый")  # must swallow the error
    await asyncio.sleep(0.1)
    edit.fail = False
    await live.push_text("второй")
    await asyncio.sleep(0.7)
    await live.stop()
    assert edit.texts == ["второй"], "one bad edit broke every later one"


# --- the stop / result race --------------------------------------------------


async def test_no_edits_after_stop() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.push([seg("один")])
    await live.stop()
    settled = len(edit.texts)
    await live.push([seg("один два")])
    await asyncio.sleep(0.1)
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

    live = LiveText(Slow(), interval=0.5)
    await live.start()
    await live.push([seg("привет")])
    while events != ["edit-start"]:
        await asyncio.sleep(0.01)
    await live.stop()
    assert events == ["edit-start", "edit-end"], "the edit outlived stop()"


async def test_stop_is_idempotent() -> None:
    live = LiveText(Recorder(), interval=0.5)
    await live.start()
    await live.push([seg("привет")])
    await live.stop()
    await live.stop()  # handlers stop in finally and again before restore


async def test_stop_without_start_or_pushes_is_safe() -> None:
    await LiveText(Recorder()).stop()


async def test_start_is_idempotent() -> None:
    edit = Recorder()
    live = LiveText(edit, interval=0.5)
    await live.start()
    await live.start()  # a second start must not spawn a second worker
    await live.push_text("a")
    await asyncio.sleep(0.1)
    await live.stop()
    assert edit.texts == ["a"]


def _long_body() -> str:
    return "x" * 9000


async def test_push_text_truncates_an_oversized_body() -> None:
    """A 600-token answer must not be rejected by Telegram as too long."""
    edit = Recorder()
    live = LiveText(edit, interval=0.5, limit=200)
    await live.start()
    await live.push_text(_long_body())
    await _until(lambda: edit.texts)
    await live.stop()
    assert len(edit.texts[0]) <= 200
    assert edit.texts[0].endswith("…")
