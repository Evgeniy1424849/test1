"""Точка входа: python -m bot.main"""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeAllGroupChats, Message

from .ai import AIService
from .config import load_settings
from .db import Database
from . import changes
from .handlers import child, common, group, parent
from .middlewares import UserMiddleware
from .net import make_session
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
    else:
        logging.info("ИИ: модель %s через %s", ai.text_model, settings.openai_base_url or "api.openai.com")
        if not ai.voice_enabled:
            logging.warning("Голос (Whisper/TTS) отключён: OpenRouter его не поддерживает. "
                            "Задайте AUDIO_API_KEY (ключ OpenAI), чтобы включить голосовые.")

    bot = Bot(settings.bot_token, session=make_session(), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    reminders = ReminderService(bot, db, ai, settings)

    dp = Dispatcher(storage=MemoryStorage(), db=db, ai=ai, reminders=reminders, settings=settings)
    dp.update.outer_middleware(UserMiddleware(db))
    dp.include_routers(
        common.router, group.router, group.sos_router, changes.router, child.router, parent.router, fallback
    )

    await bot.set_my_commands(
        [BotCommand(command="start", description="Главное меню"),
         BotCommand(command="help", description="Помощь")]
    )
    await bot.set_my_commands(
        [BotCommand(command="status", description="Статус за сегодня"),
         BotCommand(command="report", description="Отчёт за день"),
         BotCommand(command="doctor", description="PDF-отчёт для врача"),
         BotCommand(command="plan", description="Изменить расписание текстом"),
         BotCommand(command="link", description="Подключить группу к семье")],
        scope=BotCommandScopeAllGroupChats(),
    )
    await reminders.start()
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        reminders.shutdown()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
