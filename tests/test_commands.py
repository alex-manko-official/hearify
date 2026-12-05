"""The "/" menu and the four informational commands.

These are the only surface a newcomer sees without reading anything, so they are
worth pinning down: the menu must actually be published for both scopes, every
registered command must have a handler, and `/stats` must not leak metrics to a
random user — it used to, because `is_allowed` was mistaken for "is admin".
"""

from __future__ import annotations

import pytest
from aiogram import Bot
from aiogram.types import Chat, Message, User
from app.commands import GROUP_COMMANDS, PRIVATE_COMMANDS, register
from app.config import Settings
from app.handlers.guest import build_router


def make_settings(**kw) -> Settings:
    base = {"BOT_TOKEN": "1:x"}
    base.update(kw)
    return Settings(**base)


class MenuBot(Bot):
    """Bot без сети: запоминает set_my_commands вместо отправки."""

    def __init__(self) -> None:
        super().__init__(token="42:TEST")
        self.calls: list = []

    async def __call__(self, method, request_timeout=None):
        if type(method).__name__ == "SetMyCommands":
            self.calls.append(method)
        return True


def test_private_and_group_lists_are_distinct() -> None:
    """Group scope is deliberately smaller: no /stats, no /id, no /start."""
    private = {c.command for c in PRIVATE_COMMANDS}
    group = {c.command for c in GROUP_COMMANDS}
    assert group < private
    assert "stats" not in group
    assert "id" not in group
    assert "start" not in group


def test_every_command_fits_telegram_limits() -> None:
    """Telegram rejects a command over 32 chars and a description over 256."""
    for cmd in PRIVATE_COMMANDS + GROUP_COMMANDS:
        assert 1 <= len(cmd.command) <= 32
        assert cmd.command == cmd.command.lower()
        assert cmd.command.isascii()
        assert cmd.description
        assert len(cmd.description) <= 256


async def test_register_publishes_both_scopes() -> None:
    bot = MenuBot()
    await register(bot)
    scopes = [type(c.scope).__name__ for c in bot.calls]
    assert scopes == ["BotCommandScopeDefault", "BotCommandScopeAllGroupChats"]
    assert len(bot.calls[0].commands) == len(PRIVATE_COMMANDS)
    assert len(bot.calls[1].commands) == len(GROUP_COMMANDS)


async def test_register_survives_a_failure() -> None:
    """A menu is a nicety; a Telegram error here must not stop polling."""

    class Broken(MenuBot):
        async def __call__(self, method, request_timeout=None):
            raise RuntimeError("telegram is down")

    await register(Broken())  # must not raise


class CommandBot(Bot):
    """Bot, который перехватывает исходящие сообщения."""

    def __init__(self) -> None:
        super().__init__(token="42:TEST")
        self.sent: list = []

    async def __call__(self, method, request_timeout=None):
        if type(method).__name__ == "SendMessage":
            self.sent.append(method)
        return type("R", (), {"message_id": 1, "date": 0, "chat": method.chat_id})()

    async def me(self):
        return User(id=42, is_bot=True, first_name="Hearify", username="HearifyBot")


def _msg(text: str, *, chat_type: str = "private", user_id: int = 42) -> Message:
    chat = Chat(id=user_id, type=chat_type)
    user = User(id=user_id, is_bot=False, first_name="A")
    return Message(message_id=1, date=0, chat=chat, from_user=user, text=text)


def _handler_for(command: str):
    """Достаём обработчик из собранного роутера по имени функции."""
    router = build_router()
    names = {"help": "on_help", "commands": "on_commands", "privacy": "on_privacy", "id": "on_id"}
    name = names[command]
    for msg_handler in router.message.handlers:
        if getattr(msg_handler.callback, "__name__", "") == name:
            return msg_handler
    return None


@pytest.mark.parametrize("command", ["help", "commands", "privacy", "id"])
def test_each_listed_command_has_a_handler(command: str) -> None:
    """Меню обещает команды; каждая из них должна быть маршрутизирована."""
    assert _handler_for(command) is not None, f"/{command} is in the menu but has no handler"


async def test_stats_is_admin_only() -> None:
    """/stats used to answer anyone: `is_allowed` is not an admin check."""
    from app.handlers.guest import build_router as build

    router = build()
    settings = make_settings(ADMIN_USER_IDS="6086829279")
    handler = next(
        h for h in router.message.handlers if getattr(h.callback, "__name__", "") == "on_stats"
    )

    class FakeStorage:
        async def stats(self, _hours):
            raise AssertionError("metrics must not even be read for a non-admin")

    # чужой человек в личке -> отказ, и storage не тронут
    bot = CommandBot()
    msg = _msg("/stats", user_id=1).as_(bot)
    await handler.callback(msg, settings, FakeStorage())
    assert bot.sent, "a non-admin should get an explicit refusal in private"
    assert "private" in bot.sent[-1].text.lower()


async def test_stats_works_for_an_admin() -> None:
    from app.handlers.guest import build_router as build

    router = build()
    settings = make_settings(ADMIN_USER_IDS="6086829279")
    handler = next(
        h for h in router.message.handlers if getattr(h.callback, "__name__", "") == "on_stats"
    )

    class FakeStorage:
        async def stats(self, _hours):
            return {"total": 5, "ok": 4, "users": 2, "seconds": 120}

    bot = CommandBot()
    msg = _msg("/stats", user_id=6086829279).as_(bot)
    await handler.callback(msg, settings, FakeStorage())
    assert bot.sent
    assert "5 requests" in bot.sent[-1].text
