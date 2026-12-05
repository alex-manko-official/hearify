"""Live transcript while the model works.

Instead of a progress bar that guesses, the message being transcribed fills in
with the real text as the engine decodes it. The user sees their words appear,
which is both more honest and better looking than a bar that invents percentages.

Three rules, each paid for by a bug:

* **Edits are paced.** Telegram allows roughly one edit per second per chat.
  The decoder produces a segment every ~1.5 s on the GPU box, but a short clip
  can burst several at once, so `stream_interval` throttles the pushes.
* **A push can never outlive the result.** The final text is written only after
  `LiveText.stop()` returns; a frame still on the wire would otherwise land
  after the real text and truncate it.
* **A failed edit is decoration.** A rejected push is logged and dropped; it
  must never break the reply.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from time import monotonic

from app import texts
from app.services.formatting import fit_escaped, plain

log = logging.getLogger(__name__)

EditFn = Callable[[str], Awaitable[object]]

# Single source of truth for the max length of one Telegram message.
MAX_MESSAGE_CHARS = 4096

# The tail that tells the user the text is still growing. Ellipsis, not a
# spinner: it reads as "unfinished sentence" rather than "loading".
GROWING = "▍"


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


class LiveText:
    """Throttled message editor fed with partial transcripts.

    The placeholder is sent by the caller, because the edit target does not
    exist until the message does — in guest mode it is an ``inline_message_id``
    that only arrives with the send result.

    One background worker owns every edit. That buys three things at once:
    pushes never block the decoder (they just store the newest text), edits
    can never arrive out of order (one sender), and the pacing is a property
    of the worker rather than of each caller.

    Usage::

        live = LiveText(edit, interval=1.0)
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
        interval: float = 1.0,
        start_text: str = "",
    ) -> None:
        self._edit = edit
        self._limit = limit
        # Floor well above the flood limit: two edits inside 0.5 s in one chat
        # is already asking for a 429.
        self._interval = max(interval, 0.5)
        self._start_text = start_text or texts.BUSY
        self._latest: str | None = None
        self._last_sent = ""
        self._last_at = float("-inf")
        self._wake = asyncio.Event()
        self._halt = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return self._edit is not None

    def placeholder(self) -> str:
        return self._start_text

    def body(self, text: str) -> str:
        """What the message should read for a given amount of decoded text."""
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
        await self.push_text(live_body(text, self._limit) or self._start_text)

    async def push_text(self, body: str) -> None:
        """Hand over a fully rendered message text, throttled the same way."""
        if not self.enabled or self._halt.is_set():
            return
        # A long model answer would exceed one Telegram message; truncate here
        # so the live edit is never rejected as too long.
        if len(body) > self._limit:
            body = fit_escaped(body, self._limit)
        if body == self._latest:
            return
        self._latest = body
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
            wait = self._interval - (monotonic() - self._last_at)
            if wait > 0:
                # A fixed deadline, not a per-push one: text arriving during the
                # wait must not push the send further out, or a chatty decoder
                # would starve the message. `stop()` cuts the wait short.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._halt.wait(), wait)
            if self._halt.is_set():
                return
            body = self._latest
            if body is None or body == self._last_sent:
                continue
            try:
                await self._edit(body)
            except Exception as exc:  # a push must never break the reply
                log.debug("live transcript push not applied: %s", exc)
                continue
            self._last_sent = body
            self._last_at = monotonic()

    async def stop(self) -> None:
        """Stop the worker and let the edit it is running finish.

        The caller writes the final transcript right after this returns. An edit
        still on the wire would otherwise land after it and truncate it, so the
        worker is awaited rather than cancelled.

        Idempotent: handlers stop in a ``finally`` and again before restoring.
        """
        self._halt.set()
        self._wake.set()
        worker, self._worker = self._worker, None
        self._latest = None
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)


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
