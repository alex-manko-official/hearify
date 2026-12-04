"""Animated progress: bar rendering, frame order and the stop-before-result rule.

The important property is not how pretty a frame looks, but that the animation
can never overwrite the real reply or keep editing after the handler is done.
"""

from __future__ import annotations

import asyncio

from app.services import animation as an
from app.services.animation import Frame, ProgressReporter, bar, render


def test_bar_clamps_out_of_range_shares() -> None:
    assert bar(0) == an.BAR_EMPTY * an.BAR_CELLS
    assert bar(1) == an.BAR_FULL * an.BAR_CELLS
    assert bar(-3) == an.BAR_EMPTY * an.BAR_CELLS
    assert bar(9) == an.BAR_FULL * an.BAR_CELLS


def test_bar_fills_proportionally() -> None:
    assert bar(0.5).count(an.BAR_FULL) == 5
    assert bar(0.25).count(an.BAR_FULL) == 2  # round(2.5) -> 2 in banker's rounding


def test_render_contains_stage_percent_and_seconds() -> None:
    text = render(Frame("🎤", 0.45, "Listening"), 7.4)
    assert "Listening" in text
    assert "45%" in text
    assert "7s" in text
    assert "▰" in text


def test_transcription_frames_are_strictly_increasing() -> None:
    shares = [f.share for f in an.transcription_frames()]
    assert shares == sorted(shares)
    assert len(set(shares)) == len(shares), "a repeating share would look like a stuck bar"


def test_transcription_frames_never_claim_completion() -> None:
    """The bar must not hit 100%: the result is what finishes the job."""
    assert all(f.share < 1.0 for f in an.transcription_frames())


def test_llm_frames_strip_trailing_ellipsis() -> None:
    """render() adds "…", so a label that already has it would read "…..."""
    frames = an.llm_frames("🌐", "Translating…")
    assert all("……" not in render(f) for f in frames)
    assert any("Translating" in render(f) for f in frames)


def test_initial_uses_first_frame() -> None:
    frames = an.transcription_frames()
    assert an.initial(frames) == render(frames[0], 0.0)


class Recorder:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.fail = False

    async def __call__(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("telegram said no")
        self.texts.append(text)


async def test_reporter_edits_and_stops() -> None:
    edit = Recorder()
    reporter = ProgressReporter(edit, an.transcription_frames(), interval=1.0)
    await reporter.start()
    assert reporter.running
    await asyncio.sleep(0.05)
    await reporter.stop()
    assert not reporter.running


async def test_stop_is_idempotent() -> None:
    edit = Recorder()
    reporter = ProgressReporter(edit, an.transcription_frames(), interval=1.0)
    await reporter.start()
    await reporter.stop()
    await reporter.stop()  # handlers call it in finally and again before restore
    assert not reporter.running


async def test_stop_without_start_is_safe() -> None:
    reporter = ProgressReporter(Recorder(), an.transcription_frames())
    await reporter.stop()


async def test_no_editor_means_no_task() -> None:
    reporter = ProgressReporter(None, an.transcription_frames())
    await reporter.start()
    assert not reporter.running
    await reporter.stop()


async def test_failing_edit_does_not_kill_the_loop() -> None:
    """A rejected frame is decoration; the request must survive it."""
    edit = Recorder()
    edit.fail = True
    reporter = ProgressReporter(edit, an.transcription_frames(), interval=1.0)
    await reporter.start()
    await asyncio.sleep(1.05)  # let at least one frame fail
    assert reporter.running, "the loop stopped after a failed edit"
    await reporter.stop()


async def test_no_edits_after_stop() -> None:
    edit = Recorder()
    reporter = ProgressReporter(edit, an.transcription_frames(), interval=1.0)
    await reporter.start()
    await asyncio.sleep(1.5)  # immediate frame + one paced frame
    await reporter.stop()
    settled = len(edit.texts)
    await asyncio.sleep(1.5)
    assert len(edit.texts) == settled, "a stale frame was written after stop"


async def test_stop_waits_for_in_flight_edit() -> None:
    """The regression that matters: a frame landing after the result is written.

    The handler writes the transcript right after stop() returns. If stop()
    cancelled the request instead of letting it finish, the cancelled edit could
    still reach Telegram and replace the transcript with "Listening…".
    """
    events: list[str] = []

    class Slow:
        async def __call__(self, text: str) -> None:
            events.append("edit-start")
            await asyncio.sleep(0.4)
            events.append("edit-end")

    reporter = ProgressReporter(Slow(), an.transcription_frames(), interval=1.0)
    await reporter.start()
    await asyncio.sleep(0.1)  # the immediate first frame is now in flight
    assert events == ["edit-start"]
    await reporter.stop()
    # stop() must not return while an edit is still on the wire.
    assert events == ["edit-start", "edit-end"]
    n = len(events)
    await asyncio.sleep(1.0)
    assert len(events) == n


async def test_sequence_stops_at_last_frame() -> None:
    """No wrap-around: the bar must never jump from 92% back to 15%."""
    edit = Recorder()
    frames = an.transcription_frames()
    reporter = ProgressReporter(edit, frames, interval=1.0)
    await reporter.start()
    await asyncio.sleep(4.5)  # first frame is immediate, then 1s apart
    await reporter.stop()
    # Frames 2..N are edited; the first one is the placeholder sent by the caller.
    assert len(edit.texts) == len(frames) - 1
    assert "15%" not in "".join(edit.texts)


async def test_first_frame_is_immediate() -> None:
    """Short voice messages finish in ~1 s, so waiting one interval shows nothing."""
    edit = Recorder()
    frames = an.transcription_frames()
    reporter = ProgressReporter(edit, frames, interval=1.2)
    await reporter.start()
    await asyncio.sleep(0.3)
    await reporter.stop()
    assert len(edit.texts) == 1
    assert "45%" in edit.texts[0]


def test_text_at_clamps_instead_of_wrapping() -> None:
    frames = an.transcription_frames()
    reporter = ProgressReporter(None, frames, interval=1.0)
    assert reporter.text_at(0) == an.render(frames[0], 0.0)
    assert "92%" in reporter.text_at(len(frames) - 1)
    assert "92%" in reporter.text_at(len(frames) + 5)


async def test_frames_are_written_in_increasing_order() -> None:
    import re

    edit = Recorder()
    frames = an.transcription_frames()
    reporter = ProgressReporter(edit, frames, interval=1.0)
    await reporter.start()
    await asyncio.sleep(4.5)
    await reporter.stop()
    shares = [int(re.search(r"(\d+)%", t).group(1)) for t in edit.texts]
    assert shares == sorted(shares)
    assert len(set(shares)) == len(shares)


def test_interval_floor_protects_against_flood_limits() -> None:
    fast = ProgressReporter(Recorder(), an.transcription_frames(), interval=0.01)
    assert fast._interval >= 1.0
