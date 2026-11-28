"""Сценарии роли «Родитель»: подтверждение приёма, голосовой чек-ин, запись к врачу, SOS."""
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
from ..db import Database, parse_dt
from ..keyboards import parent_menu
from ..middlewares import RoleFilter
from ..scheduler import ReminderService

log = logging.getLogger(__name__)

router = Router(name="parent")
router.message.filter(RoleFilter("parent"))
router.callback_query.filter(RoleFilter("parent"))


class ParentInput(StatesGroup):
    feeling = State()
    doctor = State()


def first_name(user: dict) -> str:
    return user["full_name"].split()[0]


@router.callback_query(F.data.startswith("taken:"))
async def taken(cb: CallbackQuery, db: Database, reminders: ReminderService, db_user: dict) -> None:
    log_id = int(cb.data.split(":")[1])
    row = await db.get_log(log_id)
    if not row or row["family_id"] != db_user["family_id"]:
        await cb.answer("Напоминание не найдено", show_alert=True)
        return
    if row["status"] == "taken":
        await cb.answer("Уже отмечено ✅")
        return
    was_missed = row["status"] == "missed"
    await db.mark_taken(log_id, reminders.now())
    for job_id in (f"remind:{log_id}", f"escalate:{log_id}"):
        if reminders.scheduler.get_job(job_id):
            reminders.scheduler.remove_job(job_id)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer(
        f"✅ <b>Отлично, {html.escape(first_name(db_user))}!</b>\n"
        f"Отметил: {html.escape(row['med_name'])}. Берегите себя 🌷"
    )
    await cb.answer("Записано!")
    if was_missed:  # дети уже получили алерт — сообщаем, что всё в порядке
        await reminders.notify_children(
            row["family_id"],
            f"✅ {html.escape(db_user['full_name'])} всё-таки принял(а) "
            f"<b>{html.escape(row['med_name'])}</b> (плановое время "
            f"{parse_dt(row['scheduled_time']).strftime('%H:%M')}).",
        )


@router.message(F.text == t.BTN_MY_MEDS)
async def my_meds(message: Message, db: Database, reminders: ReminderService, db_user: dict) -> None:
    meds = await db.list_medications(db_user["family_id"])
    if not meds:
        await message.answer("Пока лекарств нет. Дети добавят их, и я начну напоминать 🌷")
        return
    logs = await db.logs_for_day(db_user["family_id"], reminders.now().date())
    status = {(l["medication_id"], parse_dt(l["scheduled_time"]).strftime("%H:%M")): l["status"] for l in logs}
    schedule = sorted((hhmm, m) for m in meds for hhmm in m["schedule_times"])
    lines = ["💊 <b>ВАШИ ЛЕКАРСТВА НА СЕГОДНЯ</b>\n"]
    for hhmm, m in schedule:
        icon = t.STATUS_ICONS.get(status.get((m["id"], hhmm), ""), "🕒")
        lines.append(
            f"{icon} <b>{hhmm} — {html.escape(m['name'].upper())}</b> {html.escape(m['dosage'])}"
            + (f"\n      {html.escape(m['instructions'])}" if m["instructions"] else "")
        )
    await message.answer("\n".join(lines))


@router.message(F.text == t.BTN_FEELING)
async def feeling(message: Message, state: FSMContext) -> None:
    await state.set_state(ParentInput.feeling)
    await message.answer(
        "🎙 <b>Как вы себя чувствуете?</b>\n\n"
        "Нажмите на микрофон и расскажите голосом. Или напишите текстом.\n"
        "Например: <i>«Всё хорошо, давление 120 на 80»</i>"
    )


@router.message(F.text == t.BTN_DOCTOR)
async def doctor(message: Message, state: FSMContext) -> None:
    await state.set_state(ParentInput.doctor)
    await message.answer(
        "🏥 <b>К какому врачу хотите записаться?</b>\n\n"
        "Скажите голосом или напишите, например: <i>«К кардиологу, лучше утром»</i>.\n"
        "Я передам детям."
    )


@router.message(F.text == t.BTN_SOS)
async def sos(message: Message, state: FSMContext, reminders: ReminderService, db_user: dict) -> None:
    await state.clear()
    n = await reminders.notify_children(
        db_user["family_id"],
        f"🆘 <b>СРОЧНО!</b> {html.escape(db_user['full_name'])} нажал(а) кнопку «Срочно детям» "
        f"в {reminders.now().strftime('%H:%M')}. Позвоните как можно скорее!",
    )
    if n:
        await message.answer(
            "🆘 <b>Дети уже получили сообщение и скоро свяжутся с вами.</b>\n\n"
            "Если вам очень плохо — звоните <b>103</b> или <b>112</b>.",
            reply_markup=parent_menu(),
        )
    else:
        await message.answer("Пока никто из детей не подключён. Если плохо — звоните <b>103</b> или <b>112</b>.")


async def _handle_parent_message(
    message: Message, state: FSMContext, db: Database, ai: AIService,
    reminders: ReminderService, db_user: dict, text: str, is_voice: bool,
) -> None:
    current = await state.get_state()
    hint = "doctor_request" if current == ParentInput.doctor.state else (
        "checkin" if current == ParentInput.feeling.state else None
    )
    await state.clear()
    analysis = await ai.analyze_checkin(text, hint)
    kind = analysis["kind"]
    await db.add_checkin(
        db_user["family_id"], db_user["id"], text,
        analysis["mood_summary"] or ("Запрос записи к врачу" if kind == "doctor_request" else ""),
        reminders.now(),
    )
    who = html.escape(db_user["full_name"])
    src = "🎙 голосом" if is_voice else "✍️ текстом"
    quote = f"«{html.escape(text)}»"
    if kind == "doctor_request":
        header = f"🏥 <b>Заявка на запись к врачу</b> от {who} ({src})"
    elif kind == "help":
        header = f"🆘 <b>Тревожное сообщение</b> от {who} ({src}) — рекомендуется срочно связаться!"
    else:
        header = f"💬 <b>Самочувствие</b> — {who} ({src})"
    body = [header, quote]
    if analysis["details"] and analysis["details"] != text:
        body.append(f"📌 Суть: {html.escape(analysis['details'])}")
    if analysis["mood_summary"]:
        body.append(f"🙂 Оценка: {html.escape(analysis['mood_summary'])}")
    body.append(t.DISCLAIMER)
    await reminders.notify_children(db_user["family_id"], "\n\n".join(body))

    if kind == "doctor_request":
        reply = "🏥 Передал детям вашу просьбу о записи к врачу. Они всё организуют 🌷"
    elif kind == "help":
        reply = "🆘 Я сообщил детям. Если вам очень плохо — звоните <b>103</b> или <b>112</b>."
    else:
        reply = f"Спасибо, {html.escape(first_name(db_user))}! Передал детям 🌷"
    if is_voice:
        reply = f"Я услышал: <i>{quote}</i>\n\n" + reply
    await message.answer(reply, reply_markup=parent_menu())


@router.message(F.voice | F.audio)
async def voice(
    message: Message, state: FSMContext, db: Database, ai: AIService,
    reminders: ReminderService, bot: Bot, db_user: dict,
) -> None:
    if not ai.enabled:
        await message.answer("Голосовые пока недоступны 😔 Пожалуйста, напишите текстом.")
        return
    buf = io.BytesIO()
    await bot.download(message.voice or message.audio, destination=buf)
    try:
        text = await ai.transcribe(buf.getvalue())
    except Exception:
        log.exception("Transcription failed")
        await message.answer("😔 Не расслышал. Попробуйте ещё раз, пожалуйста.")
        return
    if not text:
        await message.answer("😔 Не расслышал. Попробуйте ещё раз, пожалуйста.")
        return
    await _handle_parent_message(message, state, db, ai, reminders, db_user, text, is_voice=True)


@router.message(F.text, ~F.text.startswith("/"))
async def free_text(
    message: Message, state: FSMContext, db: Database, ai: AIService,
    reminders: ReminderService, db_user: dict,
) -> None:
    await _handle_parent_message(message, state, db, ai, reminders, db_user, message.text, is_voice=False)
