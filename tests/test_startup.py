"""Startup resilience.

Two failures are covered here, both of which were seen in production:

1. A single connection reset during the first handshake with Telegram killed the
   process before polling started. The box reaches Telegram through a pinned
   datacenter IP and the provider drops individual connections, so the handshake
   has to survive them.
2. When the process did die, it did not actually exit: ctranslate2 keeps
   non-daemon threads and CPython waits for them forever. Docker reported "Up"
   while the bot was doing nothing, and with the health check disabled nothing
   restarted it.
"""

from __future__ import annotations

import asyncio

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from app.main import _connect, _gpu_keepalive


class FakeBot:
    """Fails a given number of times before succeeding."""

    def __init__(self, failures: int = 0, exc: Exception | None = None) -> None:
        self.remaining = failures
        self.exc = exc or TelegramNetworkError(method=None, message="reset by peer")
        self.get_me_calls = 0
        self.webhook_calls = 0

    async def get_me(self):
        self.get_me_calls += 1
        if self.remaining > 0:
            self.remaining -= 1
            raise self.exc
        return type(
            "Me",
            (),
            {"username": "bot", "supports_guest_queries": True, "supports_inline_queries": False},
        )()

    async def delete_webhook(self, **kw):
        self.webhook_calls += 1


@pytest.fixture
def sleeps() -> list[float]:
    return []


def _sleep_recorder(record: list[float]):
    async def _sleep(seconds: float) -> None:
        record.append(seconds)

    return _sleep


async def test_connect_succeeds_first_try(sleeps) -> None:
    bot = FakeBot(failures=0)
    me = await _connect(bot, sleep=_sleep_recorder(sleeps))
    assert me.username == "bot"
    assert sleeps == []
    assert bot.get_me_calls == 1
    assert bot.webhook_calls == 1


async def test_connect_retries_through_network_errors(sleeps) -> None:
    """A dropped connection must not be fatal: the next attempt goes through."""
    bot = FakeBot(failures=3)
    me = await _connect(bot, sleep=_sleep_recorder(sleeps))
    assert me.username == "bot"
    assert bot.get_me_calls == 4
    assert sleeps == [2.0, 4.0, 8.0]
    assert bot.webhook_calls == 1  # webhook cleared only after a successful getMe


async def test_connect_backoff_is_capped(sleeps) -> None:
    bot = FakeBot(failures=8)
    await _connect(bot, sleep=_sleep_recorder(sleeps), initial_delay=2.0, max_delay=10.0)
    assert sleeps == [2.0, 4.0, 8.0, 10.0, 10.0, 10.0, 10.0, 10.0]


async def test_connect_does_not_retry_auth_errors(sleeps) -> None:
    """A bad token will never start working; retrying it would spin forever."""
    bot = FakeBot(failures=1, exc=TelegramUnauthorizedError(method=None, message="unauthorized"))
    with pytest.raises(TelegramUnauthorizedError):
        await _connect(bot, sleep=_sleep_recorder(sleeps))
    assert sleeps == []
    assert bot.get_me_calls == 1


async def test_connect_is_cancellable_while_sleeping() -> None:
    """Shutdown must not be blocked by an endless retry loop."""
    bot = FakeBot(failures=10**6)

    async def slow_sleep(_seconds: float) -> None:
        await asyncio.sleep(3600)

    task = asyncio.create_task(_connect(bot, sleep=slow_sleep))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# --- GPU keep-alive ---


class _CountingEngine:
    """Stands in for the ASR engine and records each keep-alive probe."""

    model_name = "counting"

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[object, float]] = []
        self._fail = fail

    async def transcribe(self, audio_path, duration, language=None, *, on_partial=None):
        from app.asr.engine import Segment, Transcript

        self.calls.append((audio_path, duration))
        if self._fail:
            raise RuntimeError("cuda exploded")
        return Transcript(
            text="",
            language=None,
            language_probability=0.0,
            duration=duration,
            asr_ms=1,
            segments=[Segment(start=0.0, end=1.0, text="")],
        )

    async def warmup(self) -> None:
        return None


async def test_keepalive_probes_the_model_repeatedly(tmp_path) -> None:
    """The wake-up cost lands on the first real message; probe before it hits."""
    engine = _CountingEngine()
    audio = tmp_path / "_warmup.wav"
    audio.write_bytes(b"RIFF")

    task = asyncio.create_task(_gpu_keepalive(engine, interval=0.01))
    try:
        await asyncio.sleep(0.1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert len(engine.calls) >= 2, "the probe must repeat, not run once"
    assert all(duration == 1.0 for _, duration in engine.calls)


async def test_keepalive_survives_model_failures(tmp_path) -> None:
    """A broken probe must not kill the loop, and must not escape as a crash."""
    engine = _CountingEngine(fail=True)

    task = asyncio.create_task(_gpu_keepalive(engine, interval=0.01))
    try:
        await asyncio.sleep(0.1)
        assert not task.done(), "the loop must keep running after a failure"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert len(engine.calls) >= 2


async def test_keepalive_is_cancellable_while_sleeping() -> None:
    """Shutdown must not wait for the next probe."""
    engine = _CountingEngine()

    task = asyncio.create_task(_gpu_keepalive(engine))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine.calls == []


def test_interpreter_exits_despite_non_daemon_threads() -> None:
    """The fix for the "container Up, bot dead" state.

    ctranslate2 spawns non-daemon threads and never joins them, so a normal
    interpreter exit waits for them forever. Run a child that mimics that and
    assert it is gone — with ``os._exit`` and without it, then compare.
    """
    import subprocess
    import sys
    import textwrap

    hanging = textwrap.dedent(
        """
        import sys, threading, time
        threading.Thread(target=lambda: [time.sleep(0.1) for _ in iter(int, 1)]).start()
        print("exiting", flush=True)
        sys.exit(0)
        """
    )
    fixed = textwrap.dedent(
        """
        import os, threading, time
        threading.Thread(target=lambda: [time.sleep(0.1) for _ in iter(int, 1)]).start()
        print("exiting", flush=True)
        os._exit(0)
        """
    )
    try:
        subprocess.run([sys.executable, "-c", hanging], timeout=2, capture_output=True)
        hung = False
    except subprocess.TimeoutExpired:
        hung = True
    assert hung, "a non-daemon thread should keep the plain interpreter alive"

    proc = subprocess.run([sys.executable, "-c", fixed], timeout=5, capture_output=True)
    assert proc.returncode == 0
