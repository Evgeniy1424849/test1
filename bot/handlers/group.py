"""Групповой режим: семейный чат в Telegram.

* Привязка: ссылка `?startgroup=g_КОД` из «🔗 Пригласить в семью» или команда `/link КОД`.
  Привязать может только координатор этой семьи.
* В группу приходят вечерние сводки, заявки и алерты (алерты дублируются в личку).
* Команды: /status, /report, /doctor, /unlink, /plan <текст>.
* Изменения расписания свободным текстом — сообщение с упоминанием бота (@bot …)
  или ответ на сообщение бота. ИИ готовит изменения, координатор подтверждает кнопкой.
  (Боту в группе по умолчанию видны только команды, упоминания и ответы — этого достаточно.)
"""
from __future__ import annotations

import html
import re

from aiogram import Bot, F, Router
from aiogram.filters import ChatMemberUpdatedFilter, Command, CommandObject, CommandStart, JOIN_TRANSITION
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from ..ai import AIService
from ..changes import propose
from ..db import Database
from ..keyboards import doctor_period
from ..scheduler import ReminderService
from .child import send_doctor_report

router = Router(name="group")
router.message.filter(F.chat.type.in_({"group", "supergroup"}))

NOT_LINKED = ("Эта группа ещё не подключена к семье. Координатор может подключить её командой "
              "<code>/link КОД</code> (код — в «🔗 Пригласить в семью» в личке с ботом).")


async def _link(message: Message, db: Database, code: str, db_user: dict | None) -> None:
    family = await db.get_family_by_code(code)
    if not family:
        await message.reply("😔 Код не найден.")
        return
    if not db_user or db_user["role"] != "child" or db_user["family_id"] != family["id"]:
        await message.reply("Подключить группу может только координатор этой семьи. "
                            "Сначала зарегистрируйтесь в личке с ботом.")
        return
    await db.set_group(family["id"], message.chat.id)
    await message.answer(
        f"✅ Группа подключена к семье «{html.escape(family['name'])}».\n\n"
        "Сюда будут приходить вечерние сводки, заявки и алерты.\n"
        "Команды: /status — статус за сегодня, /report — отчёт, /doctor — PDF для врача.\n"
        "Чтобы изменить расписание, напишите мне с упоминанием, например:\n"
        f"<i>«@{(await message.bot.me()).username} завтра мама едет к кардиологу в 14:00, "
        "отмени утренний приём мочегонного»</i>"
    )


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION))
async def bot_added(event: ChatMemberUpdated, db: Database) -> None:
    if event.chat.type not in {"group", "supergroup"}:
        return
    if await db.get_family_by_group(event.chat.id):
        return
    await event.bot.send_message(event.chat.id, "👋 Привет! Я Семейный ИИ-координатор.\n\n" + NOT_LINKED)


@router.message(CommandStart(deep_link=True))
async def start_in_group(message: Message, command: CommandObject, db: Database, db_user: dict | None) -> None:
    prefix, _, code = (command.args or "").partition("_")
    if prefix == "g" and code:
        await _link(message, db, code, db_user)


@router.message(Command("link"))
async def link_cmd(message: Message, command: CommandObject, db: Database, db_user: dict | None) -> None:
    if not command.args:
        await message.reply("Использование: <code>/link КОД</code>")
        return
    await _link(message, db, command.args.strip(), db_user)


async def _family(message: Message, db: Database) -> dict | None:
    family = await db.get_family_by_group(message.chat.id)
    if not family:
        await message.reply(NOT_LINKED)
    return family


@router.message(Command("unlink"))
async def unlink_cmd(message: Message, db: Database, db_user: dict | None) -> None:
    family = await _family(message, db)
    if not family:
        return
    if not db_user or db_user["role"] != "child" or db_user["family_id"] != family["id"]:
        await message.reply("Отключить группу может только координатор семьи.")
        return
    await db.set_group(family["id"], None)
    await message.reply("Группа отключена. Сводки снова будут приходить каждому в личку.")


@router.message(Command("status"))
async def status_cmd(message: Message, db: Database, reminders: ReminderService) -> None:
    if family := await _family(message, db):
        await message.answer(await reminders.status_text(family["id"]))


@router.message(Command("report"))
async def report_cmd(message: Message, db: Database, reminders: ReminderService) -> None:
    if family := await _family(message, db):
        await message.answer(await reminders.build_report(family["id"]))


@router.message(Command("doctor"))
async def doctor_cmd(message: Message, db: Database) -> None:
    if await _family(message, db):
        kb = doctor_period()
        for row in kb.inline_keyboard:
            for b in row:
                b.callback_data = "g" + b.callback_data  # gdoc:N — обрабатывается по группе
        await message.answer("📄 PDF-отчёт для врача — за какой период?", reply_markup=kb)


@router.callback_query(F.data.startswith("gdoc:"))
async def doctor_group_cb(cb: CallbackQuery, db: Database, ai: AIService, reminders: ReminderService) -> None:
    family = await db.get_family_by_group(cb.message.chat.id)
    if not family:
        await cb.answer("Группа не подключена", show_alert=True)
        return
    await send_doctor_report(cb, db, ai, reminders, family["id"], int(cb.data.split(":")[1]))


async def _command_from_group(
    message: Message, text: str, db: Database, ai: AIService, reminders: ReminderService, db_user: dict | None
) -> None:
    family = await _family(message, db)
    if not family:
        return
    if not db_user or db_user["role"] != "child" or db_user["family_id"] != family["id"]:
        me = await message.bot.me()
        await message.reply(
            "Менять расписание могут только координаторы семьи. Подключитесь по ссылке-приглашению "
            f"для брата/сестры в личке с @{me.username}."
        )
        return
    await propose(message, db, ai, reminders, db_user, text)


@router.message(Command("plan"))
async def plan_cmd(
    message: Message, command: CommandObject, db: Database, ai: AIService,
    reminders: ReminderService, db_user: dict | None,
) -> None:
    if not command.args:
        await message.reply("Напишите после команды, что изменить: <code>/plan аспирин теперь в 10:00</code>")
        return
    await _command_from_group(message, command.args, db, ai, reminders, db_user)


@router.message(F.text)
async def mention_or_reply(
    message: Message, bot: Bot, db: Database, ai: AIService, reminders: ReminderService, db_user: dict | None
) -> None:
    me = await bot.me()
    mention = f"@{me.username}".lower()
    text = message.text or ""
    is_reply = bool(message.reply_to_message and message.reply_to_message.from_user
                    and message.reply_to_message.from_user.id == me.id)
    if mention not in text.lower() and not is_reply:
        return  # обычная переписка семьи — не вмешиваемся
    clean = re.sub(re.escape(mention), "", text, flags=re.I).strip(" ,:")
    if not clean:
        await message.reply("Я здесь 👋 Напишите, что изменить в расписании, или /status.")
        return
    await _command_from_group(message, clean, db, ai, reminders, db_user)


# --- ответ ребёнка на SOS (работает и в личке, и в группе, поэтому без фильтра чата)
sos_router = Router(name="sos_answer")


@sos_router.callback_query(F.data.startswith("sos:ans:"))
async def sos_answer(cb: CallbackQuery, db: Database, reminders: ReminderService, db_user: dict | None) -> None:
    sos = await db.get_sos(int(cb.data.split(":")[2]))
    if not sos or not db_user or db_user["role"] != "child" or db_user["family_id"] != sos["family_id"]:
        await cb.answer("Это не ваш вызов", show_alert=True)
        return
    who = html.escape(db_user["full_name"])
    if not await db.answer_sos(sos["id"], db_user["id"]):
        other = await db.get_user_by_id(sos["answered_by"])
        await cb.answer(f"Уже отвечает {other['full_name'] if other else 'другой координатор'}", show_alert=True)
        return
    await cb.answer("Родитель увидит, что вы звоните")
    parent = await db.get_user_by_id(sos["user_id"])
    if parent:
        await reminders._send(parent["telegram_id"],
                              f"📞 <b>{who} уже звонит вам!</b> Держите телефон рядом 🌷")
    await reminders.notify_children(sos["family_id"], f"📞 {who} взял(а) вызов на себя и звонит.",
                                    urgent=True, exclude_user_id=db_user["id"])
