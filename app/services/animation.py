"""Live transcript that types itself out while the model works.

Instead of a progress bar that guesses, the message fills in with the real text
as it is decoded. But the decoder is chunky: faster-whisper hands over a whole
segment (often 100+ characters) at once, and rendering that in one edit looks
like a paste, not like typing.

So decoded text goes into a *target* and the worker reveals it gradually, a word
or two per tick, catching up faster when a lot is waiting. The user sees their
words trickle in.

Three rules, each paid for by a bug:

* **Pushes never block the decoder.** ``push()`` only stores the newest text and
  wakes the worker; the ASR thread returns immediately.
* **One worker owns every edit.** Order is guaranteed, bursts coalesce, and the
  pacing is a property of the worker rather than of each caller.
* **A push can never outlive the result.** ``stop()`` awaits the worker, so an
  edit still on the wire cannot land after the final transcript and truncate it.

Every edit is best-effort: a rejected one is logged, and a flood-control wait is
honoured instead of hammering the API.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Awaitable, Callable
from time import monotonic

from app import texts
from app.services.formatting import fit_escaped, plain

log = logging.getLogger(__name__)

EditFn = Callable[[str], Awaitable[object]]
RenderFn = Callable[[str], str]

# Single source of truth for the max length of one Telegram message.
MAX_MESSAGE_CHARS = 4096

# The tail that tells the user the text is still growing. A block cursor, not a
# spinner: it reads as "unfinished sentence" rather than "loading".
GROWING = "▍"

# Measured on the live bot: 60 consecutive edits with no delay were accepted, so
# Telegram's per-chat edit limit is far looser than the "one per second" folklore.
# 0.2 s still leaves a wide margin while looking continuous to the eye.
DEFAULT_TICK = 0.2

# Never go below this, whatever the config says: even a fast loop must not turn
# into an unbounded burst.
MIN_TICK = 0.1

# How long the buffer may take to drain when a lot of text is waiting. Small
# enough to feel immediate, large enough to be seen as typing.
CATCH_UP_SECONDS = 2.5

# Ceiling on how much a single tick may reveal, so a huge backlog still arrives
# in readable steps rather than in one jump.
MAX_CHARS_PER_TICK = 24


def live_body(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Render decoded-so-far text as an in-progress message body.

    Whitespace is collapsed and a block cursor is appended, so the message keeps
    the shape of the final transcript while obviously still being written.
    """
    body = " ".join(text.split())
    if not body:
        return ""
    # Leave room for the cursor after escaping expands `&` to `&amp;`.
    return fit_escaped(plain(body), limit - 2) + GROWING


def _common_prefix(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def reveal_next(
    shown: str,
    target: str,
    *,
    interval: float,
    catch_up: float = CATCH_UP_SECONDS,
    max_step: int = MAX_CHARS_PER_TICK,
) -> str:
    """Return the next prefix of `target` to display after `shown`.

    The step size is proportional to what is waiting: a small backlog advances a
    word at a time, a large one advances faster so the display never falls badly
    behind the decoder. Cuts land on word boundaries, because showing half a
    word and completing it on the next tick reads as a glitch, not as typing.
    """
    if not target.startswith(shown):
        # The target was replaced (truncation, a different answer): resume from
        # whatever the two still share instead of starting over in mid-air.
        shown = shown[: _common_prefix(shown, target)]
    remaining = len(target) - len(shown)
    if remaining <= 0:
        return target

    ticks = max(1.0, catch_up / max(interval, MIN_TICK))
    step = min(max_step, max(1, math.ceil(remaining / ticks)))
    cut = len(shown) + step
    if cut < len(target) and not target[cut].isspace():
        # Prefer cutting back to the last whole word...
        back = target.rfind(" ", len(shown), cut)
        if back > len(shown):
            cut = back
        else:
            # ...otherwise round up to the next word boundary, so a short
            # backlog still advances a word at a time instead of a character.
            ahead = target.find(" ", cut, len(shown) + max_step)
            cut = ahead if ahead != -1 else min(len(target), len(shown) + max_step)
    return target[:cut]


class LiveText:
    """Throttled message editor fed with partial transcripts.

    The placeholder is sent by the caller, because the edit target does not
    exist until the message does — in guest mode it is an ``inline_message_id``
    that only arrives with the send result.

    Usage::

        live = LiveText(edit, interval=0.2)
        await live.start()
        try:
            await engine.transcribe(..., on_partial=live.push)
        finally:
            await live.stop()
    """

    def __init__(
        self,
        edit: EditFn | None,
        *,
        limit: int = MAX_MESSAGE_CHARS,
        interval: float = DEFAULT_TICK,
        start_text: str = "",
        render: RenderFn | None = None,
    ) -> None:
        self._edit = edit
        self._limit = limit
        self._interval = max(interval, MIN_TICK)
        self._start_text = start_text or texts.BUSY
        self._render = render
        self._target: str | None = None
        self._shown = ""
        self._last_sent = ""
        self._not_before = 0.0
        self._wake = asyncio.Event()
        self._halt = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return self._edit is not None

    @property
    def interval(self) -> float:
        return self._interval

    def placeholder(self) -> str:
        return self._start_text

    def body(self, text: str) -> str:
        """What the message should read for a given amount of decoded text."""
        if self._render is not None:
            return self._render(text) or self._start_text
        rendered = live_body(text, self._limit)
        return rendered or self._start_text

    # ------------------------------------------------------------------ pushes

    async def push(self, segments) -> None:
        """Hand over the segments decoded so far. Cheap, never blocks, never raises."""
        if not self.enabled:
            return
        text = " ".join(s.text.strip() for s in segments if s.text and s.text.strip())
        if not text:
            return
        await self.push_text(text)

    async def push_text(self, text: str) -> None:
        """Hand over the full text known so far.

        The text is *not* rendered here: it becomes the target the worker types
        towards, which is what keeps a 100-character segment from appearing as
        one lump.
        """
        if not self.enabled or self._halt.is_set():
            return
        if text == self._target:
            return
        self._target = text
        self._wake.set()

    # ------------------------------------------------------------------ worker

    async def start(self) -> None:
        if self._edit is None or self._worker is not None:
            return
        self._worker = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        assert self._edit is not None
        while True:
            await self._wake.wait()
            self._wake.clear()
            if self._halt.is_set():
                return

            while not self._halt.is_set():
                target = self._target
                if target is None:
                    break
                nxt = reveal_next(self._shown, target, interval=self._interval)
                if nxt == self._shown:
                    break

                body = self.body(nxt)
                if body == self._last_sent:
                    self._shown = nxt
                else:
                    if self._not_before > monotonic():
                        # Blocked by a flood wait: come back when it expires.
                        delay = self._not_before - monotonic()
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(self._halt.wait(), delay)
                        self._wake.set()
                        break
                    if not await self._send(body):
                        # Rejected: do not advance, retry after the back-off.
                        break
                    self._shown = nxt

                if nxt == target:
                    break
                # Pace the next slice; `stop()` cuts the wait short.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._halt.wait(), self._interval)

    async def _send(self, body: str) -> bool:
        """Send one edit. False means "not now, retry", True means "handled"."""
        assert self._edit is not None
        try:
            await self._edit(body)
        except Exception as exc:  # a push must never break the reply
            wait = getattr(exc, "retry_after", None)
            if isinstance(wait, int) and wait > 0:
                # Flood control: honour it instead of hammering the API. The
                # deadline is stored so every following push waits it out as
                # well, not just this run.
                log.warning("live transcript flood wait: %ss", wait)
                self._not_before = monotonic() + wait
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._halt.wait(), wait)
                self._wake.set()
                return False
            # "message is not modified" means the message already reads this
            # way; anything else is equally non-fatal. Either way the run must
            # keep going, so the slice counts as handled.
            log.debug("live transcript push not applied: %s", exc)
            return True
        self._last_sent = body
        return True

    async def stop(self, *, drain_for: float = 1.5) -> None:
        """Finish typing what is buffered, then stop.

        The caller writes the final transcript right after this returns, so any
        text still buffered would appear as one last jump. Giving the worker a
        moment to type it out makes the hand-off invisible; ``drain_for`` bounds
        that wait so a long backlog cannot delay the real answer.

        An edit still on the wire after that is awaited, not cancelled — it
        could otherwise land after the final text and truncate it.

        Idempotent: handlers stop in a ``finally`` and again before restoring.
        """
        if drain_for > 0 and self._worker is not None and not self._worker.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._drained(), drain_for)
        self._halt.set()
        self._wake.set()
        worker, self._worker = self._worker, None
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)

    async def _drained(self) -> None:
        """Wait until everything buffered has been typed out."""
        while self._target is not None and self._shown != self._target:
            if self._halt.is_set():
                return
            await asyncio.sleep(0.05)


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
