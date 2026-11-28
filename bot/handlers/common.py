"""Регистрация: выбор роли, создание семьи, привязка по инвайт-коду / дип-линку."""
from __future__ import annotations

import html

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..db import Database
from ..keyboards import child_menu, parent_menu, role_choice

router = Router(name="common")
router.message.filter(F.chat.type == "private")


class Join(StatesGroup):
    waiting_code = State()


async def invite_text(bot: Bot, family: dict) -> str:
    me = await bot.get_me()
    code = family["invite_code"]
    return (
        f"🏠 <b>{html.escape(family['name'])}</b>\n\n"
        f"Код приглашения: <code>{code}</code>\n\n"
        f"👵 Ссылка для родителя (перешлите её маме или папе):\n"
        f"https://t.me/{me.username}?start=p_{code}\n\n"
        f"🤝 Ссылка для брата/сестры (второй координатор):\n"
        f"https://t.me/{me.username}?start=c_{code}\n\n"
        f"👪 Добавить бота в семейную группу (сводки и алерты придут туда):\n"
        f"https://t.me/{me.username}?startgroup=g_{code}"
    )


def greeting(user: dict) -> tuple[str, object]:
    if user["role"] == "child":
        return (
            "Главное меню координатора. Отправьте текст или фото рецепта — я добавлю лекарства.",
            child_menu(),
        )
    return (
        f"<b>{html.escape(user['full_name'].split()[0])}, здравствуйте!</b> 🌷\n\n"
        "Я буду напоминать вам о лекарствах.\n"
        "Кнопки внизу всегда под рукой. Можно просто записать голосовое сообщение 🎙",
        parent_menu(),
    )


async def join_family(
    message: Message, db: Database, code: str, role: str, state: FSMContext
) -> bool:
    family = await db.get_family_by_code(code)
    if not family:
        await message.answer("😔 Такой код не найден. Проверьте его и отправьте ещё раз.")
        return False
    user = await db.upsert_user(message.from_user.id, message.from_user.full_name, role, family["id"])
    await state.clear()
    text, kb = greeting(user)
    await message.answer(f"✅ Вы в семье «{html.escape(family['name'])}».\n\n{text}", reply_markup=kb)
    others = [m for m in await db.family_members(family["id"], "child") if m["telegram_id"] != user["telegram_id"]]
    who = "Родитель" if role == "parent" else "Координатор"
    for c in others:
        try:
            await message.bot.send_message(
                c["telegram_id"], f"🎉 {who} <b>{html.escape(user['full_name'])}</b> присоединился к семье."
            )
        except Exception:
            pass
    return True


@router.message(CommandStart(deep_link=True))
async def start_deeplink(
    message: Message, command: CommandObject, db: Database, state: FSMContext, db_user: dict | None
) -> None:
    payload = command.args or ""
    prefix, _, code = payload.partition("_")
    if prefix in {"p", "c"} and code:
        if db_user:
            await message.answer("ℹ️ Вы уже зарегистрированы — переходим в другую семью по приглашению.")
        await join_family(message, db, code, "parent" if prefix == "p" else "child", state)
        return
    await start(message, state, db_user)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, db_user: dict | None) -> None:
    await state.clear()
    if db_user:
        text, kb = greeting(db_user)
        await message.answer(text, reply_markup=kb)
        return
    await message.answer(
        "👋 Здравствуйте! Я <b>Семейный ИИ-координатор</b>.\n\n"
        "Напоминаю пожилым родителям о лекарствах, а детям сообщаю, если что-то пошло не так.\n\n"
        "Кто вы?",
        reply_markup=role_choice(),
    )


@router.callback_query(F.data == "role:child")
async def role_child(cb: CallbackQuery, db: Database, bot: Bot, db_user: dict | None) -> None:
    if db_user:
        await cb.answer("Вы уже зарегистрированы", show_alert=True)
        return
    surname = cb.from_user.last_name or cb.from_user.first_name
    family = await db.create_family(f"Семья {surname}")
    await db.upsert_user(cb.from_user.id, cb.from_user.full_name, "child", family["id"])
    await cb.message.edit_text("✅ Семья создана!")
    await cb.message.answer(await invite_text(bot, family), disable_web_page_preview=True)
    await cb.message.answer(
        "Дальше: отправьте мне список лекарств текстом (например, "
        "<i>«Аспирин 100мг утром, Омепразол 20мг вечером до еды»</i>) или фото рецепта.",
        reply_markup=child_menu(),
    )
    await cb.answer()


@router.callback_query(F.data.in_({"role:parent", "role:child_join"}))
async def role_with_code(cb: CallbackQuery, state: FSMContext) -> None:
    role = "parent" if cb.data == "role:parent" else "child"
    await state.set_state(Join.waiting_code)
    await state.update_data(role=role)
    await cb.message.edit_text("🔑 Отправьте код приглашения (6 символов), который вам прислали дети.")
    await cb.answer()


@router.message(Join.waiting_code, F.text)
async def got_code(message: Message, state: FSMContext, db: Database) -> None:
    data = await state.get_data()
    await join_family(message, db, message.text, data.get("role", "parent"), state)


@router.message(Command("help"))
async def help_cmd(message: Message) -> None:
    await message.answer(
        "<b>Как пользоваться</b>\n\n"
        "👨‍👩‍👧 <b>Дети:</b> добавляйте лекарства текстом или фото рецепта, смотрите статус за день, "
        "получайте алерты о пропусках и вечернюю сводку в 21:00.\n\n"
        "👵 <b>Родители:</b> нажимайте «✅ Я выпил(а)» под напоминанием, отправляйте голосовые о самочувствии, "
        "кнопка «🆘 Срочно детям» сразу оповестит детей и попросит геопозицию.\n\n"
        "👪 <b>Семейная группа:</b> добавьте бота по ссылке из «🔗 Пригласить в семью». В группе: "
        "/status, /report, /doctor, а изменения расписания — сообщением с упоминанием бота или ответом на его сообщение.\n\n"
        "/start — главное меню"
    )
