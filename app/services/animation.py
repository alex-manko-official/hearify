"""Animated progress for slow actions.

Telegram has no native progress bar for bots, so the only animation available is
repeatedly editing one message. Three rules keep it from doing more harm than
good:

* edits are spaced by ``interval`` — Telegram allows roughly one edit per second
  per chat, and going faster gets the bot flood-limited;
* the loop is stopped *before* the result is written, so the final text can never
  be replaced by a stale frame;
* every frame edit is best-effort: a failed edit is logged and ignored, it must
  never break the real reply.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from time import monotonic

from app import texts, texts_actions

log = logging.getLogger(__name__)

BAR_CELLS = 10
BAR_FULL = "▰"
BAR_EMPTY = "▱"

EditFn = Callable[[str], Awaitable[object]]
SleepFn = Callable[[float], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class Frame:
    """One step of the animation.

    ``share`` is the fraction of the bar that is filled. Frames in a sequence
    must have strictly increasing shares, otherwise the bar jumps backwards and
    looks broken.
    """

    icon: str
    share: float
    stage: str


def to_frames(raw: Sequence[tuple[str, float, str]]) -> tuple[Frame, ...]:
    return tuple(Frame(icon, share, stage) for icon, share, stage in raw)


def bar(share: float) -> str:
    filled = max(0, min(BAR_CELLS, round(share * BAR_CELLS)))
    return BAR_FULL * filled + BAR_EMPTY * (BAR_CELLS - filled)


def render(frame: Frame, elapsed: float = 0.0) -> str:
    """Two short lines: what is happening, how far along, how long it has taken."""
    return (
        f"{frame.icon} <b>{frame.stage}…</b>\n"
        f"{bar(frame.share)} <b>{round(frame.share * 100)}%</b> · {int(elapsed)}s"
    )


def initial(frames: Sequence[Frame]) -> str:
    """Text for the placeholder that is sent before any work starts."""
    return render(frames[0], 0.0)


class ProgressReporter:
    """Edits one message through a sequence of frames until stopped.

    The placeholder is sent by the caller (with :func:`initial`), because the
    edit target does not exist until the message does — for guest mode the
    target is an ``inline_message_id`` that only arrives with the send result.
    """

    def __init__(
        self,
        edit: EditFn | None,
        frames: Sequence[Frame],
        *,
        interval: float = 1.2,
        sleep: SleepFn = asyncio.sleep,
        clock: Callable[[], float] = monotonic,
        stop_grace: float = 5.0,
    ) -> None:
        self._edit = edit
        self._frames = frames
        self._interval = max(interval, 1.0)
        self._sleep = sleep
        self._clock = clock
        self._stop_grace = stop_grace
        self._started = 0.0
        self._task: asyncio.Task[None] | None = None
        self._stopped = True

    @property
    def running(self) -> bool:
        return self._task is not None and not self._stopped

    def text_at(self, index: int, elapsed: float = 0.0) -> str:
        """Frame text for step ``index``, clamped to the last frame.

        Wrapping around would make the bar jump from 92% back to 15%, which reads
        as a bug. Once the sequence ends the last frame simply stays on screen
        until the real result replaces it.
        """
        frame = self._frames[min(index, len(self._frames) - 1)]
        return render(frame, elapsed)

    async def start(self) -> None:
        if self._edit is None or self._task is not None:
            return
        self._stopped = False
        self._started = self._clock()
        self._task = asyncio.create_task(self._loop())

    async def _sleep_until(self, seconds: float) -> bool:
        """Sleep in small steps so `stop()` is felt quickly. False if stopped."""
        waited = 0.0
        step = 0.2
        while waited < seconds:
            if self._stopped:
                return False
            await self._sleep(min(step, seconds - waited))
            waited += step
        return not self._stopped

    async def _loop(self) -> None:
        """Advance the bar.

        The first step happens immediately rather than after one interval: on the
        GPU box a short voice message is done in under a second, so waiting 1.2 s
        before the first edit meant the bar never moved at all for the common
        case. Everything after the first step is paced by ``interval``.
        """
        index = 1
        while True:
            if index == 1:
                if self._stopped:
                    return
            elif not await self._sleep_until(self._interval):
                return
            if index >= len(self._frames):
                # The sequence is exhausted; the last frame stays until the
                # result overwrites it, so stop editing rather than loop.
                return
            assert self._edit is not None
            try:
                await self._edit(self.text_at(index, self._clock() - self._started))
            except Exception as exc:  # a frame must never break the reply
                log.debug("progress frame %d not applied: %s", index, exc)
            index += 1

    async def stop(self) -> None:
        """Stop animating and make sure no edit is in flight afterwards.

        This matters more than it looks: the caller writes the real transcript
        right after this returns. A cancelled-but-already-sent frame edit could
        land *after* that write and overwrite the transcript with "Listening…".
        So the running loop is first awaited (it exits within one sleep step, or
        after the current edit finishes, whichever comes first), and only a loop
        that ignores the flag for longer than ``stop_grace`` is cancelled.

        Idempotent: handlers stop the reporter in a ``finally`` and again before
        restoring text, and the second call must be harmless.
        """
        self._stopped = True
        task, self._task = self._task, None
        if task is None:
            return
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), timeout=self._stop_grace)
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def react(bot, chat_id: int, message_id: int, emoji: str | None) -> None:
    """Best-effort reaction. ``None`` clears whatever reaction is there.

    Bots may only react in chats that allow reactions, and private-chat messages
    of the user are the usual target. Every failure is swallowed on purpose:
    decoration must never be the reason a request fails.
    """
    from aiogram.types import ReactionTypeEmoji

    reaction = None
    if emoji:
        reaction = [ReactionTypeEmoji(type="emoji", emoji=emoji)]
    try:
        await bot.set_message_reaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=reaction,
        )
    except Exception as exc:
        log.debug("reaction %r failed: %s", emoji, exc)


class Typing:
    """Keeps the "bot is typing…" indicator alive for the duration of a block."""

    def __init__(self, bot, chat_id: int, *, action: str = "typing") -> None:
        self._sense = None
        self._bot = bot
        self._chat_id = chat_id
        self._action = action

    async def __aenter__(self) -> Typing:
        from aiogram.utils.chat_action import ChatActionSender

        self._sense = ChatActionSender(
            bot=self._bot,
            chat_id=self._chat_id,
            action=self._action,
        )
        try:
            await self._sense.__aenter__()
        except Exception as exc:
            log.debug("typing indicator not started: %s", exc)
            self._sense = None
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._sense is None:
            return
        try:
            await self._sense.__aexit__(*exc_info)
        except Exception as exc:
            log.debug("typing indicator not stopped: %s", exc)


def transcription_frames() -> tuple[Frame, ...]:
    """Bar sequence for the ASR run.

    The engine reports no intermediate progress, so the shares are a plausible
    curve rather than measured percentages. That is why the bar never claims
    100% before the real text is in: "Almost there" is the last stage.
    """
    return to_frames(
        [
            ("🎧", 0.15, texts.STAGE_DOWNLOAD),
            ("🎤", 0.45, texts.STAGE_LISTEN),
            ("✍️", 0.75, texts.STAGE_WRITE),
            ("✨", 0.92, texts.STAGE_DONE),
        ]
    )


def llm_frames(icon: str, busy_text: str) -> tuple[Frame, ...]:
    """Bar sequence for a local-model call.

    Loading the model dominates the very first request of the day (about 7 s on
    the GPU box), so a third of the bar is spent on that stage.

    ``busy_text`` is the label without a trailing ellipsis: :func:`render`
    appends it, otherwise the stage would read "Translating……".
    """
    stage = busy_text.rstrip("…. ")
    return to_frames(
        [
            (icon, 0.1, texts_actions.STAGE_LOAD_MODEL),
            ("💭", 0.35, stage),
            (icon, 0.7, texts_actions.STAGE_THINK),
            ("✨", 0.9, texts_actions.STAGE_POLISH),
        ]
    )
