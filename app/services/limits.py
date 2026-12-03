"""Rate limit: token bucket на пользователя + глобальный семафор."""

from __future__ import annotations

import asyncio
import logging
import time

from app import texts
from app.config import Settings
from app.storage.db import Storage

log = logging.getLogger(__name__)


class RateLimiter:
    """Пер-юзерный лимит по скользящему окну, состояние в SQLite.

    Окно намеренно скользящее (а не бакет), чтобы рестарт процесса не давал
    бонусных запросов: всё считается по таблице usage.
    """

    def __init__(self, storage: Storage, settings: Settings) -> None:
        self._storage = storage
        self._per_minute = settings.rate_per_user_minute
        self._per_hour = settings.rate_per_user_hour
        self._semaphore = asyncio.Semaphore(settings.global_concurrency)
        self._user_locks: dict[int, asyncio.Lock] = {}

    def _lock(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = self._user_locks[user_id] = asyncio.Lock()
        return lock

    async def acquire(self, user_id: int) -> tuple[bool, str | None]:
        """Returns (allowed, refusal_reason)."""
        async with self._lock(user_id):
            now = time.time()
            in_minute = await self._storage.count_since(user_id, now - 60)
            if in_minute >= self._per_minute:
                return False, texts.RATE_PER_MINUTE.format(n=self._per_minute)
            in_hour = await self._storage.count_since(user_id, now - 3600)
            if in_hour >= self._per_hour:
                return False, texts.RATE_PER_HOUR.format(n=self._per_hour)
            return True, None

    def slot(self) -> asyncio.Semaphore:
        """Global slot held during transcription."""
        return self._semaphore
