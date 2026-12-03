import pytest
from app.config import Settings
from app.services.limits import RateLimiter
from app.storage.db import Storage


@pytest.fixture
async def storage(tmp_path):
    st = Storage(tmp_path / "test.db")
    await st.open()
    yield st
    await st.close()


def make_settings(**kw) -> Settings:
    base = {
        "BOT_TOKEN": "1:x",
        "RATE_PER_USER_MINUTE": 3,
        "RATE_PER_USER_HOUR": 5,
    }
    base.update(kw)
    return Settings(**base)


async def test_allows_first_requests(storage) -> None:
    limiter = RateLimiter(storage, make_settings())
    for _ in range(3):
        ok, reason = await limiter.acquire(1)
        assert ok, reason
        await storage.log_usage(
            user_id=1,
            chat_id=1,
            duration=1,
            asr_ms=10,
            chars=5,
            status="ok",
            model="fake",
        )


async def test_blocks_over_minute_limit(storage) -> None:
    limiter = RateLimiter(storage, make_settings())
    for _ in range(3):
        ok, _ = await limiter.acquire(1)
        assert ok
        await storage.log_usage(
            user_id=1,
            chat_id=1,
            duration=1,
            asr_ms=10,
            chars=5,
            status="ok",
            model="fake",
        )
    ok, reason = await limiter.acquire(1)
    assert not ok
    assert "minute" in (reason or "")


async def test_hour_limit(storage) -> None:
    limiter = RateLimiter(storage, make_settings(RATE_PER_USER_MINUTE=100))
    for _ in range(5):
        ok, _ = await limiter.acquire(1)
        assert ok
        await storage.log_usage(
            user_id=1,
            chat_id=1,
            duration=1,
            asr_ms=10,
            chars=5,
            status="ok",
            model="fake",
        )
    ok, reason = await limiter.acquire(1)
    assert not ok
    assert "hour" in (reason or "")


async def test_users_are_independent(storage) -> None:
    limiter = RateLimiter(storage, make_settings(RATE_PER_USER_MINUTE=1))
    ok, _ = await limiter.acquire(1)
    assert ok
    await storage.log_usage(
        user_id=1,
        chat_id=1,
        duration=1,
        asr_ms=10,
        chars=5,
        status="ok",
        model="fake",
    )
    ok1, _ = await limiter.acquire(1)
    ok2, _ = await limiter.acquire(2)
    assert not ok1
    assert ok2


async def test_failed_requests_do_not_count(storage) -> None:
    limiter = RateLimiter(storage, make_settings(RATE_PER_USER_MINUTE=1))
    await storage.log_usage(
        user_id=1,
        chat_id=1,
        duration=1,
        asr_ms=0,
        chars=0,
        status="asr_error",
        model="fake",
    )
    ok, _ = await limiter.acquire(1)
    assert ok


async def test_dedup_markers(storage) -> None:
    assert not await storage.seen_before("q1")
    await storage.mark_seen("q1")
    assert await storage.seen_before("q1")
