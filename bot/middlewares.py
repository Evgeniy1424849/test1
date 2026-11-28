from __future__ import annotations

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.filters import Filter
from aiogram.types import TelegramObject

from .db import Database


class UserMiddleware(BaseMiddleware):
    """Подкладывает в хендлеры `db_user` — запись пользователя из БД (или None)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = data.get("event_from_user")
        data["db_user"] = await self.db.get_user(tg_user.id) if tg_user else None
        return await handler(event, data)


class RoleFilter(Filter):
    def __init__(self, role: str) -> None:
        self.role = role

    async def __call__(self, event: TelegramObject, db_user: dict | None = None) -> bool:
        return db_user is not None and db_user["role"] == self.role
