"""Точка входа: python -m bot.main"""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, Message

from .ai import AIService
from .config import load_settings
from .db import Database
from .handlers import child, common, parent
from .middlewares import UserMiddleware
from .scheduler import ReminderService

fallback = Router(name="fallback")


@fallback.message(F.chat.type == "private")
async def unknown(message: Message, db_user: dict | None) -> None:
    if db_user is None:
        await message.answer("Нажмите /start, чтобы начать.")
    else:
        await message.answer("Не понял 🤔 Воспользуйтесь кнопками меню или /help.")


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    settings = load_settings()
    os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)

    db = Database(settings.db_path)
    await db.connect()
    ai = AIService(settings)
    if not ai.enabled:
        logging.warning("OPENAI_API_KEY не задан: упрощённый режим (без голоса, фото и ИИ-отчётов)")

    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    reminders = ReminderService(bot, db, ai, settings)

    dp = Dispatcher(storage=MemoryStorage(), db=db, ai=ai, reminders=reminders, settings=settings)
    dp.update.outer_middleware(UserMiddleware(db))
    dp.include_routers(common.router, child.router, parent.router, fallback)

    await bot.set_my_commands(
        [BotCommand(command="start", description="Главное меню"),
         BotCommand(command="help", description="Помощь")]
    )
    await reminders.start()
    try:
        await dp.start_polling(bot)
    finally:
        reminders.shutdown()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
