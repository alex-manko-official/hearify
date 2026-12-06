"""Rate limits: short-window bursts + the daily LLM quota.

Two different things live here:

- burst limiting (per minute / per hour): protects against accidental loops;
- the daily LLM quota — 3 translate/summarize actions per 24h.

Transcription has **no daily quota**: only the burst limit applies.

Admins listed in ADMIN_USER_IDS are exempt from the LLM quota entirely.

"Day" is a rolling 24-hour window, not a calendar day: no timezone is needed,
and a restart of the process cannot hand out a fresh allowance (everything is
counted in SQLite).
"""

from __future__ import annotations

import asyncio
import logging
import time

from app import texts
from app.config import Settings
from app.storage.db import Storage

log = logging.getLogger(__name__)

DAY = 24 * 3600


class RateLimiter:
    """Per-user burst limit, daily quota and a global concurrency semaphore."""

    def __init__(self, storage: Storage, settings: Settings) -> None:
        self._storage = storage
        self._settings = settings
        self._per_minute = settings.rate_per_user_minute
        self._per_hour = settings.rate_per_user_hour
        self._daily_llm = settings.daily_llm_limit
        self._semaphore = asyncio.Semaphore(settings.global_concurrency)
        self._user_locks: dict[int, asyncio.Lock] = {}

    def _lock(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = self._user_locks[user_id] = asyncio.Lock()
        return lock

    async def acquire(self, user_id: int) -> tuple[bool, str | None]:
        """Burst check. Returns (allowed, refusal_reason)."""
        async with self._lock(user_id):
            now = time.time()
            in_minute = await self._storage.count_since(user_id, now - 60)
            if in_minute >= self._per_minute:
                return False, texts.RATE_PER_MINUTE.format(n=self._per_minute)
            in_hour = await self._storage.count_since(user_id, now - 3600)
            if in_hour >= self._per_hour:
                return False, texts.RATE_PER_HOUR.format(n=self._per_hour)
            return True, None

    async def acquire_llm(self, user_id: int, action: str) -> tuple[bool, str | None]:
        """Daily quota for one LLM action (translate / summarize). Admins exempt.

        A slot is *reserved* here, not just checked: the counter sees the
        reservation immediately, so two presses in the same second cannot both
        pass a limit of one. Generation takes seconds, and checking without
        recording let six simultaneous presses through a limit of three.

        The reservation is written as a pending row (`ok=0`) that counts against
        the quota immediately; `record_llm(ok=True)` turns it into a real action,
        and `record_llm(ok=False)` deletes it, so a failed action costs nothing.
        A callback that dies between the two leaves one unused reservation,
        which ages out of the rolling window on its own.
        """
        if self._settings.is_admin(user_id):
            return True, None
        async with self._lock(user_id):
            used = await self._storage.count_llm_since(user_id, time.time() - DAY)
            if used >= self._daily_llm:
                return False, texts.DAILY_LLM_LIMIT.format(n=self._daily_llm)
            await self._storage.log_llm(user_id=user_id, action=action, ok=False)
            return True, None

    async def record_llm(self, user_id: int, action: str, *, ok: bool = True) -> None:
        """Settle the reservation made by `acquire_llm`.

        `ok=True` marks the pending row as used; `ok=False` deletes it, so the
        slot is returned. A failure is never left in the table as a counted
        action.
        """
        if ok:
            await self._storage.complete_llm(user_id=user_id, action=action)
        else:
            await self._storage.release_llm(user_id=user_id, action=action)

    def slot(self) -> asyncio.Semaphore:
        """Global slot held during transcription."""
        return self._semaphore
