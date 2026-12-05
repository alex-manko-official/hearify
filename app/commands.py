"""Bot command menu: the list Telegram shows when the user types "/".

Registration is per-scope. Private chats get the full list; group chats get only
what a stranger needs, because `/stats` and `/id` there are noise, and `/start`
reads as spam when the bot was summoned into someone else's conversation.

A failure here is logged and ignored: the bot works without a menu, and a bad
menu must never stop polling.
"""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.types import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeDefault

log = logging.getLogger(__name__)

PRIVATE_COMMANDS: list[BotCommand] = [
    BotCommand(command="start", description="How to use me"),
    BotCommand(command="help", description="Full instructions"),
    BotCommand(command="commands", description="All commands and buttons"),
    BotCommand(command="privacy", description="What I store and for how long"),
    BotCommand(command="id", description="Show this chat's id"),
    BotCommand(command="stats", description="Last 24 hours (admins)"),
]

GROUP_COMMANDS: list[BotCommand] = [
    BotCommand(command="help", description="How to use me in this chat"),
    BotCommand(command="privacy", description="What I store and for how long"),
]


async def register(bot: Bot) -> None:
    """Publish both scopes. Never raises: a menu is a nicety, not a requirement."""
    try:
        await bot.set_my_commands(PRIVATE_COMMANDS, scope=BotCommandScopeDefault())
        await bot.set_my_commands(GROUP_COMMANDS, scope=BotCommandScopeAllGroupChats())
        log.info(
            "command menu registered: %d private, %d group",
            len(PRIVATE_COMMANDS),
            len(GROUP_COMMANDS),
        )
    except Exception:
        log.exception("could not register the command menu; continuing without it")
