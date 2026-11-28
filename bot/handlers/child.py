"""Сценарии роли «Ребёнок» (координатор)."""
from __future__ import annotations

import html
import io
import logging

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .. import texts as t
from ..ai import AIService
from ..db import Database
from ..keyboards import med_delete_list, preview_actions
from ..middlewares import RoleFilter
from ..scheduler import ReminderService
from .common import invite_text

log = logging.getLogger(__name__)

router = Router(name="child")
router.message.filter(RoleFilter("child"))
router.callback_query.filter(RoleFilter("child"))

MENU_BUTTONS = {t.BTN_STATUS, t.BTN_ADD_MED, t.BTN_MED_LIST, t.BTN_REPORT, t.BTN_INVITE}


class AddMed(StatesGroup):
    waiting_input = State()
    confirm = State()


def render_preview(parsed: dict) -> str:
    lines = ["📝 <b>Проверьте назначения:</b>\n"]
    for i, m in enumerate(parsed["medications"], 1):
        lines.append(
            f"{i}. 💊 <b>{html.escape(m['name'])}</b> {html.escape(m['dosage'])}\n"
            f"    🕒 {', '.join(m['times'])}"
            + (f"\n    📌 {html.escape(m['instructions'])}" if m["instructions"] else "")
        )
    if parsed.get("compatibility_notes"):
        lines.append(f"\n⚖️ <b>Совместимость:</b> {html.escape(parsed['compatibility_notes'])}")
    lines.append("\n" + t.DISCLAIMER)
    return "\n".join(lines)


@router.message(F.text == t.BTN_ADD_MED)
async def add_med_start(message: Message, state: FSMContext) -> None:
    await state.set_state(AddMed.waiting_input)
    await message.answer(
        "Отправьте назначения текстом или фото рецепта.\n\n"
        "Например: <i>«Аспирин 100мг утром после еды, Омепразол 20мг вечером до еды, "
        "Эналаприл 10мг 2 раза в день»</i>"
    )


async def _parse_and_preview(
    message: Message, state: FSMContext, db: Database, ai: AIService, db_user: dict,
    text: str | None, image: bytes | None,
) -> None:
    existing = [m["name"] for m in await db.list_medications(db_user["family_id"])]
    wait = await message.answer("⏳ Разбираю назначения…")
    try:
        parsed = await ai.parse_prescription(text=text, image=image, existing=existing)
    except Exception as e:
        log.exception("Prescription parsing failed")
        await wait.edit_text(f"😔 Не удалось разобрать назначения: {html.escape(str(e))}")
        return
    if not parsed["medications"]:
        await wait.edit_text("🤔 Не нашёл лекарств. Попробуйте написать, например: «Аспирин 100мг утром».")
        await state.set_state(AddMed.waiting_input)
        return
    await state.set_state(AddMed.confirm)
    await state.update_data(parsed=parsed)
    await wait.edit_text(render_preview(parsed), reply_markup=preview_actions())


@router.message(F.photo, ~F.caption.in_(MENU_BUTTONS))
async def got_photo(
    message: Message, state: FSMContext, db: Database, ai: AIService, bot: Bot, db_user: dict
) -> None:
    buf = io.BytesIO()
    await bot.download(message.photo[-1], destination=buf)
    await _parse_and_preview(message, state, db, ai, db_user, message.caption, buf.getvalue())


@router.callback_query(F.data == "med:save", AddMed.confirm)
async def med_save(
    cb: CallbackQuery, state: FSMContext, db: Database, reminders: ReminderService, db_user: dict
) -> None:
    parsed = (await state.get_data()).get("parsed")
    await state.clear()
    if not parsed:
        await cb.answer("Нечего сохранять", show_alert=True)
        return
    for m in parsed["medications"]:
        med_id = await db.add_medication(
            db_user["family_id"], m["name"], m["dosage"], m["times"], m["instructions"],
            parsed.get("compatibility_notes", ""),
        )
        med = await db.get_medication(med_id)
        reminders.schedule_medication(med)
    parents = await db.family_members(db_user["family_id"], "parent")
    tail = "" if parents else "\n\n⚠️ Родитель ещё не подключён — отправьте ему ссылку из «🔗 Пригласить в семью»."
    await cb.message.edit_text(
        cb.message.html_text + f"\n\n✅ <b>Сохранено: {len(parsed['medications'])}.</b> Напоминания включены.{tail}"
    )
    await cb.answer("Сохранено")


@router.callback_query(F.data == "med:retry")
async def med_retry(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddMed.waiting_input)
    await cb.message.edit_text("Хорошо, отправьте назначения ещё раз (текст или фото).")
    await cb.answer()


@router.callback_query(F.data == "med:cancel")
async def med_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cb.message.edit_text("❌ Отменено.")
    await cb.answer()


@router.message(F.text == t.BTN_MED_LIST)
async def med_list(message: Message, db: Database, db_user: dict) -> None:
    meds = await db.list_medications(db_user["family_id"])
    if not meds:
        await message.answer("Список пуст. Нажмите «➕ Добавить лекарства».")
        return
    lines = ["📋 <b>Назначения:</b>\n"]
    for m in meds:
        lines.append(
            f"💊 <b>{html.escape(m['name'])}</b> {html.escape(m['dosage'])} — {', '.join(m['schedule_times'])}"
            + (f"\n    📌 {html.escape(m['instructions'])}" if m["instructions"] else "")
        )
    notes = {m["compatibility_notes"] for m in meds if m["compatibility_notes"]}
    if notes:
        lines.append("\n⚖️ <b>Заметки о совместимости:</b>\n" + "\n".join(f"• {html.escape(n)}" for n in notes))
    lines.append("\n" + t.DISCLAIMER)
    await message.answer("\n".join(lines), reply_markup=med_delete_list(meds))


@router.callback_query(F.data.startswith("med:del:"))
async def med_delete(cb: CallbackQuery, db: Database, reminders: ReminderService, db_user: dict) -> None:
    med_id = int(cb.data.split(":")[2])
    med = await db.get_medication(med_id)
    if not med or med["family_id"] != db_user["family_id"]:
        await cb.answer("Не найдено", show_alert=True)
        return
    await db.deactivate_medication(med_id)
    reminders.unschedule_medication(med_id)
    meds = await db.list_medications(db_user["family_id"])
    await cb.message.edit_reply_markup(reply_markup=med_delete_list(meds))
    await cb.message.answer(f"🗑 «{html.escape(med['name'])}» удалено, напоминания отключены.")
    await cb.answer()


@router.message(F.text == t.BTN_STATUS)
async def status(message: Message, reminders: ReminderService, db_user: dict) -> None:
    await message.answer(await reminders.status_text(db_user["family_id"]))


@router.message(F.text == t.BTN_REPORT)
async def report_now(message: Message, reminders: ReminderService, db_user: dict) -> None:
    wait = await message.answer("⏳ Готовлю отчёт…")
    await wait.edit_text(await reminders.build_report(db_user["family_id"]))


@router.message(F.text == t.BTN_INVITE)
async def invite(message: Message, db: Database, bot: Bot, db_user: dict) -> None:
    family = await db.get_family(db_user["family_id"])
    await message.answer(await invite_text(bot, family), disable_web_page_preview=True)


@router.message(F.text, ~F.text.startswith("/"))
async def free_text(
    message: Message, state: FSMContext, db: Database, ai: AIService, db_user: dict
) -> None:
    """Любой текст ребёнка (вне меню) считаем списком назначений."""
    await _parse_and_preview(message, state, db, ai, db_user, message.text, None)
