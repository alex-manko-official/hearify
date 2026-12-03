"""Обход блокировки DNS-ового IP Telegram у некоторых провайдеров.

Если TG_API_IP_FALLBACK задан (например 149.154.167.220), все запросы
к api.telegram.org идут на этот IP с правильным SNI.
Зачем: DNS может отдавать 149.154.166.110, который провайдер режет по IP,
при этом другие узлы Telegram (149.154.167.220) доступны.
"""

from __future__ import annotations

import logging
import socket
from typing import Any

from aiogram.client.session.aiohttp import AiohttpSession

log = logging.getLogger(__name__)

TELEGRAM_HOSTS = ("api.telegram.org",)


class _PinnedResolver:
    """aiohttp AbstractResolver, который для нужных хостов отдаёт фиксированный IP."""

    def __init__(self, ip: str) -> None:
        self._ip = ip

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> list[dict[str, Any]]:
        if host in TELEGRAM_HOSTS:
            return [
                {
                    "hostname": host,
                    "host": self._ip,
                    "port": port,
                    "family": socket.AF_INET,
                    "proto": 0,
                    "flags": 0,
                }
            ]
        infos = await _default_resolver().resolve(host, port, family)
        return infos

    async def close(self) -> None:
        return None


_default: Any = None


def _default_resolver():
    global _default
    if _default is None:
        from aiohttp.resolver import DefaultResolver

        _default = DefaultResolver()
    return _default


def session_with_fallback(ip: str | None) -> AiohttpSession:
    session = AiohttpSession()
    if ip:
        session._connector_init["resolver"] = _PinnedResolver(ip)
        log.info("Telegram API будет резолвиться в %s (обход блокировки провайдера)", ip)
    return session
