"""Сценарии роли «Ребёнок» (координатор) в личном чате."""
from __future__ import annotations

import asyncio
import html
import io
import logging
from datetime import timedelta

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from .. import texts as t
from ..ai import AIService, parse_duration_days
from ..changes import propose
from ..db import Database, parse_dt
from ..keyboards import child_menu, doctor_period, med_delete_list, preview_actions, save_for_parent
from ..middlewares import RoleFilter
from ..report import build_doctor_report
from ..scheduler import ReminderService
from .common import invite_text

log = logging.getLogger(__name__)

router = Router(name="child")
router.message.filter(F.chat.type == "private", RoleFilter("child"))
router.callback_query.filter(RoleFilter("child"))

MENU_BUTTONS = {t.BTN_STATUS, t.BTN_ADD_MED, t.BTN_EDIT, t.BTN_MED_LIST, t.BTN_REPORT,
                t.BTN_DOCTOR_PDF, t.BTN_INVITE, t.BTN_SHARE_PHONE}
MAX_IMAGES = 5
ALBUM_WAIT = 1.5  # секунды: Telegram присылает фото альбома отдельными сообщениями

_albums: dict[str, list[bytes]] = {}


class AddMed(StatesGroup):
    waiting_input = State()
    confirm = State()


class EditSchedule(StatesGroup):
    waiting_text = State()


def render_preview(parsed: dict, from_photo: bool = False) -> str:
    head = "📸 <b>Распознал с фото. Проверьте назначения:</b>\n" if from_photo else "📝 <b>Проверьте назначения:</b>\n"
    lines = [head]
    for i, m in enumerate(parsed["medications"], 1):
        flag = " ⚠️" if m.get("needs_check") else ""
        lines.append(
            f"{i}. 💊 <b>{html.escape(m['name'])}</b> {html.escape(m['dosage'])}{flag}\n"
            f"    🕒 {', '.join(m['times'])}"
            + (f"\n    📌 {html.escape(m['instructions'])}" if m["instructions"] else "")
            + (f"\n    📆 курс: {html.escape(m['duration'])}" if m.get("duration") else "")
            + (f"\n    <i>⚠️ проверьте: {html.escape(m['note'])}</i>" if m.get("note") else "")
        )
    if parsed.get("source_notes"):
        lines.append(f"\n🔎 <b>Не удалось прочитать:</b> {html.escape(parsed['source_notes'])}")
    if parsed.get("compatibility_notes"):
        lines.append(f"\n⚖️ <b>Совместимость:</b> {html.escape(parsed['compatibility_notes'])}")
    if any(m.get("needs_check") for m in parsed["medications"]):
        lines.append("\n⚠️ Помеченное разобрано по неразборчивому почерку — сверьте с рецептом.")
    lines.append("\n" + t.DISCLAIMER)
    return "\n".join(lines)


@router.message(F.text == t.BTN_ADD_MED)
async def add_med_start(message: Message, state: FSMContext) -> None:
    await state.set_state(AddMed.waiting_input)
    await message.answer(
        "Отправьте назначения текстом или <b>фото рецепта / выписки</b> (можно несколько фото альбомом; "
        "для рукописных рецептов лучше отправить фото <i>файлом</i> — так чётче).\n\n"
        "Например: <i>«Аспирин 100мг утром после еды, Омепразол 20мг вечером до еды, "
        "Эналаприл 10мг 2 раза в день»</i>"
    )


async def _parse_and_preview(
    message: Message, state: FSMContext, db: Database, ai: AIService, db_user: dict,
    text: str | None, images: list[bytes] | None,
) -> None:
    existing = [m["name"] for m in await db.list_medications(db_user["family_id"])]
    wait = await message.answer("⏳ Распознаю рецепт…" if images else "⏳ Разбираю назначения…")
    try:
        parsed = await ai.parse_prescription(text=text, images=images, existing=existing)
    except Exception as e:
        log.exception("Prescription parsing failed")
        await wait.edit_text(f"😔 Не удалось разобрать назначения: {html.escape(str(e))}")
        return
    if not parsed["medications"]:
        reason = f"\n\n{html.escape(parsed['source_notes'])}" if parsed.get("source_notes") else ""
        await wait.edit_text(
            "🤔 Не нашёл лекарств." + reason
            + "\n\nПопробуйте сфотографировать ближе и при хорошем свете или напишите текстом, "
              "например: «Аспирин 100мг утром»."
        )
        await state.set_state(AddMed.waiting_input)
        return
    await state.set_state(AddMed.confirm)
    await state.update_data(parsed=parsed)
    await wait.edit_text(render_preview(parsed, from_photo=bool(images)), reply_markup=preview_actions())


async def _collect_images(message: Message, bot: Bot, file) -> list[bytes] | None:
    """Скачивает фото; для альбома ждёт остальные части и возвращает их одним списком."""
    buf = io.BytesIO()
    await bot.download(file, destination=buf)
    data = buf.getvalue()
    if not message.media_group_id:
        return [data]
    key = message.media_group_id
    first = key not in _albums
    _albums.setdefault(key, []).append(data)
    if not first:
        return None
    await asyncio.sleep(ALBUM_WAIT)
    return _albums.pop(key, [data])[:MAX_IMAGES]


@router.message(F.photo)
async def got_photo(
    message: Message, state: FSMContext, db: Database, ai: AIService, bot: Bot, db_user: dict
) -> None:
    images = await _collect_images(message, bot, message.photo[-1])
    if images:
        await _parse_and_preview(message, state, db, ai, db_user, message.caption, images)


@router.message(F.document.mime_type.startswith("image/"))
async def got_image_file(
    message: Message, state: FSMContext, db: Database, ai: AIService, bot: Bot, db_user: dict
) -> None:
    if message.document.file_size and message.document.file_size > 15 * 1024 * 1024:
        await message.answer("Файл слишком большой (больше 15 МБ). Отправьте фото поменьше.")
        return
    images = await _collect_images(message, bot, message.document)
    if images:
        await _parse_and_preview(message, state, db, ai, db_user, message.caption, images)


@router.message(F.document)
async def got_other_file(message: Message) -> None:
    await message.answer("Пока понимаю только фото и картинки рецептов. PDF можно отправить скриншотом 📸")


@router.callback_query(F.data.startswith("med:save"), AddMed.confirm)
async def med_save(
    cb: CallbackQuery, state: FSMContext, db: Database, reminders: ReminderService, db_user: dict
) -> None:
    parsed = (await state.get_data()).get("parsed")
    if not parsed:
        await state.clear()
        await cb.answer("Нечего сохранять", show_alert=True)
        return
    parents = await db.family_members(db_user["family_id"], "parent")
    parts = cb.data.split(":")
    if len(parts) == 2 and len(parents) > 1:
        # Несколько родителей: сначала спрашиваем, чьи это лекарства (состояние сохраняем).
        await cb.message.edit_reply_markup(reply_markup=save_for_parent(parents))
        await cb.answer("Для кого эти лекарства?")
        return
    parent_id = int(parts[2]) if len(parts) == 3 and parts[2] != "0" else None
    if parent_id is not None and parent_id not in {p["id"] for p in parents}:
        await cb.answer("Родитель не найден", show_alert=True)
        return
    await state.clear()
    today = reminders.now().date()
    courses = []
    for m in parsed["medications"]:
        days = parse_duration_days(m.get("duration"))
        end_date = today + timedelta(days=days - 1) if days else None
        med_id = await db.add_medication(
            db_user["family_id"], m["name"], m["dosage"], m["times"], m["instructions"],
            parsed.get("compatibility_notes", ""), parent_id=parent_id, end_date=end_date,
        )
        reminders.schedule_medication(await db.get_medication(med_id))
        if end_date:
            courses.append(f"{html.escape(m['name'])} — до {end_date:%d.%m}")
    whom = next((p["full_name"].split()[0] for p in parents if p["id"] == parent_id), None)
    tail = f" Для: <b>{html.escape(whom)}</b>." if whom else ""
    if courses:
        tail += "\n🏁 Курс закончится сам, я сообщу: " + "; ".join(courses) + "."
    if not parents:
        tail += "\n\n⚠️ Родитель ещё не подключён — отправьте ему ссылку из «🔗 Пригласить в семью»."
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
async def med_list(message: Message, db: Database, reminders: ReminderService, db_user: dict) -> None:
    meds = await db.list_medications(db_user["family_id"])
    if not meds:
        await message.answer("Список пуст. Нажмите «➕ Добавить лекарства».")
        return
    owners = await reminders.owner_labels(db_user["family_id"])
    lines = ["📋 <b>Назначения:</b>\n"]
    for m in meds:
        lines.append(
            f"💊 <b>{html.escape(m['name'])}</b>{owners.get(m.get('parent_id'), '')} {html.escape(m['dosage'])}"
            f" — {', '.join(m['schedule_times'])}"
            + (f"\n    📌 {html.escape(m['instructions'])}" if m["instructions"] else "")
            + (f"\n    🏁 курс до {parse_dt(m['end_date'] + ' 00:00:00'):%d.%m}" if m.get("end_date") else "")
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


# ------------------------------------------------- изменение расписания текстом
@router.message(F.text == t.BTN_EDIT)
async def edit_start(message: Message, state: FSMContext) -> None:
    await state.set_state(EditSchedule.waiting_text)
    await message.answer(
        "✏️ Напишите, что поменять, обычными словами. Например:\n\n"
        "• <i>«Завтра мама едет к кардиологу в 14:00, отмени утренний приём мочегонного»</i>\n"
        "• <i>«Аспирин теперь в 10:00»</i>\n"
        "• <i>«Эналаприл больше не принимаем»</i>\n\n"
        "Я покажу изменения и попрошу подтвердить."
    )


@router.message(EditSchedule.waiting_text, F.text, ~F.text.in_(MENU_BUTTONS))
async def edit_text(
    message: Message, state: FSMContext, db: Database, ai: AIService, reminders: ReminderService, db_user: dict
) -> None:
    await state.clear()
    await propose(message, db, ai, reminders, db_user, message.text)


# ------------------------------------------------------------ отчёт для врача
@router.message(F.text == t.BTN_DOCTOR_PDF)
async def doctor_pdf_start(message: Message) -> None:
    await message.answer(
        "📄 <b>Отчёт для врача</b>\n\nСоберу в PDF приём лекарств, давление и пульс, жалобы и самочувствие. "
        "За какой период?",
        reply_markup=doctor_period(),
    )


@router.callback_query(F.data.startswith("doc:"))
async def doctor_pdf(cb: CallbackQuery, db: Database, ai: AIService, reminders: ReminderService, db_user: dict) -> None:
    await send_doctor_report(cb, db, ai, reminders, db_user["family_id"], int(cb.data.split(":")[1]))


async def send_doctor_report(
    cb: CallbackQuery, db: Database, ai: AIService, reminders: ReminderService, family_id: int, days: int
) -> None:
    await cb.answer("Готовлю PDF…")
    wait = await cb.message.answer(f"⏳ Собираю дневник за {days} дн…")
    try:
        pdf, filename, data = await build_doctor_report(db, ai, family_id, days, reminders.now())
    except Exception:
        log.exception("Doctor report failed")
        await wait.edit_text("😔 Не получилось собрать отчёт. Попробуйте ещё раз.")
        return
    taken, missed = data.totals()
    total = taken + missed
    adherence = f"{round(100 * taken / total)}%" if total else "нет данных"
    await cb.message.answer_document(
        BufferedInputFile(pdf, filename=filename),
        caption=(f"📄 Дневник пациента за {data.start:%d.%m}–{data.end:%d.%m}\n"
                 f"Приём лекарств: {adherence} · измерений давления: {sum(1 for v in data.vitals if v['systolic'])} · "
                 f"сообщений: {len(data.checkins)}\n\nПокажите врачу на приёме или распечатайте."),
    )
    await wait.delete()


# ------------------------------------------------------------- прочее
@router.message(F.contact)
async def got_contact(message: Message, db: Database, db_user: dict) -> None:
    if message.contact.user_id != message.from_user.id:
        await message.answer("Нужен ваш собственный номер — нажмите кнопку «📞 Мой номер для родителя».")
        return
    phone = message.contact.phone_number
    phone = phone if phone.startswith("+") else "+" + phone
    await db.set_phone(db_user["id"], phone)
    await message.answer(
        f"✅ Номер {html.escape(phone)} сохранён. При нажатии «🆘 Срочно детям» родитель увидит кнопку, "
        "чтобы сразу вам позвонить.",
        reply_markup=child_menu(),
    )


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
