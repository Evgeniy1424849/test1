"""HTTP-сессия для Telegram с поддержкой системного прокси.

aiogram по умолчанию игнорирует переменные HTTPS_PROXY и собственные корневые сертификаты.
Если они заданы (корпоративная сеть, облачная песочница, прокси для доступа к Telegram),
используем их; иначе — стандартная сессия aiogram.
"""
from __future__ import annotations

import os
import ssl

from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp import ClientSession


class EnvProxySession(AiohttpSession):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        cafile = os.getenv("SSL_CERT_FILE")
        if cafile and os.path.exists(cafile):
            self._connector_init["ssl"] = ssl.create_default_context(cafile=cafile)

    async def create_session(self) -> ClientSession:
        if self._should_reset_connector:
            await self.close()
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                connector=self._connector_type(**self._connector_init),
                trust_env=True,  # берёт HTTPS_PROXY / NO_PROXY из окружения
            )
            self._should_reset_connector = False
        return self._session


def make_session() -> AiohttpSession | None:
    if os.getenv("HTTPS_PROXY") or os.getenv("https_proxy"):
        return EnvProxySession()
    return None
