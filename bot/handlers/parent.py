"""Сценарии роли «Родитель»: подтверждение приёма, голосовой дневник с анализом тона,
запись к врачу и «Кнопка жизни» (SOS + геопозиция + режим «Связь с детьми»)."""
from __future__ import annotations

import html
import io
import logging

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .. import texts as t
from ..ai import AIService, danger_flags
from ..db import Database, parse_dt
from ..keyboards import parent_menu, sos_menu
from ..middlewares import RoleFilter
from ..scheduler import ReminderService, tone_label

log = logging.getLogger(__name__)

router = Router(name="parent")
router.message.filter(F.chat.type == "private", RoleFilter("parent"))
router.callback_query.filter(RoleFilter("parent"))


class ParentInput(StatesGroup):
    feeling = State()
    doctor = State()
    sos = State()  # режим «Связь с детьми»


def first_name(user: dict) -> str:
    return user["full_name"].split()[0]


@router.callback_query(F.data.startswith("taken:"))
async def taken(cb: CallbackQuery, db: Database, reminders: ReminderService, db_user: dict) -> None:
    log_id = int(cb.data.split(":")[1])
    row = await db.get_log(log_id)
    if not row or row["family_id"] != db_user["family_id"]:
        await cb.answer("Напоминание не найдено", show_alert=True)
        return
    if row["parent_id"] is not None and row["parent_id"] != db_user["id"]:
        await cb.answer("Это напоминание для другого родителя", show_alert=True)
        return
    if row["status"] == "taken":
        await cb.answer("Уже отмечено ✅")
        return
    was_missed = row["status"] == "missed"
    await db.mark_taken(log_id, reminders.now())
    reminders.cancel_followups(log_id)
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
            urgent=True,
        )


@router.message(F.text == t.BTN_MY_MEDS)
async def my_meds(message: Message, db: Database, reminders: ReminderService, db_user: dict) -> None:
    meds = await db.list_medications(db_user["family_id"], parent_id=db_user["id"])
    if not meds:
        await message.answer("Пока лекарств нет. Дети добавят их, и я начну напоминать 🌷")
        return
    today = reminders.now().date()
    logs = await db.logs_for_day(db_user["family_id"], today)
    status = {(l["medication_id"], parse_dt(l["scheduled_time"]).strftime("%H:%M")): l["status"] for l in logs}
    skips = {(s["medication_id"], parse_dt(s["scheduled_time"]).strftime("%H:%M"))
             for s in await db.skips_for_day(db_user["family_id"], today)}
    schedule = sorted((hhmm, m) for m in meds for hhmm in m["schedule_times"])
    lines = ["💊 <b>ВАШИ ЛЕКАРСТВА НА СЕГОДНЯ</b>\n"]
    for hhmm, m in schedule:
        if (m["id"], hhmm) in skips:
            lines.append(f"⏭ <s>{hhmm} — {html.escape(m['name'].upper())}</s> — сегодня не нужно")
            continue
        icon = t.STATUS_ICONS.get(status.get((m["id"], hhmm), ""), "🕒")
        lines.append(
            f"{icon} <b>{hhmm} — {html.escape(m['name'].upper())}</b> {html.escape(m['dosage'])}"
            + (f"\n      {html.escape(m['instructions'])}" if m["instructions"] else "")
            + (f"\n      📆 до {parse_dt(m['end_date'] + ' 00:00:00'):%d.%m}" if m.get("end_date") else "")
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


# ------------------------------------------------------------ Кнопка жизни
@router.message(F.text == t.BTN_SOS)
async def sos(message: Message, state: FSMContext, reminders: ReminderService, db_user: dict) -> None:
    sos_id, sent = await reminders.trigger_sos(db_user)
    await state.set_state(ParentInput.sos)
    await state.update_data(sos_id=sos_id)
    if sent:
        text = ("🆘 <b>ДЕТИ УЖЕ ПОЛУЧИЛИ СИГНАЛ</b> и скоро свяжутся с вами.\n\n"
                "📍 Нажмите <b>«Отправить, где я»</b> — дети увидят вас на карте.\n"
                "🎙 Можно сказать голосом, что случилось.")
    else:
        text = "Пока никто из детей не подключён."
    await message.answer(
        text + "\n\nЕсли вам очень плохо — звоните <b>103</b> или <b>112</b>.", reply_markup=sos_menu()
    )


@router.message(F.location)
async def location(message: Message, state: FSMContext, db: Database, reminders: ReminderService, db_user: dict) -> None:
    loc = message.location
    open_sos = await db.open_sos(db_user["id"])
    who = html.escape(db_user["full_name"])
    if open_sos:
        await db.set_sos_location(open_sos["id"], loc.latitude, loc.longitude)
        header = f"📍 <b>Геопозиция {who}</b> (вызов SOS в {parse_dt(open_sos['created_at']):%H:%M}):"
    else:
        header = f"📍 {who} поделился(ась) геопозицией:"
    await reminders.notify_children(db_user["family_id"], header, urgent=bool(open_sos))
    await reminders.send_location_to_children(db_user["family_id"], loc.latitude, loc.longitude)
    await message.answer("✅ <b>Дети видят, где вы.</b> Оставайтесь на месте, если можете 🌷",
                         reply_markup=sos_menu() if open_sos else parent_menu())


@router.message(F.text == t.BTN_CALL_CHILDREN)
async def call_children(message: Message, db: Database, bot: Bot, db_user: dict) -> None:
    children = await db.family_members(db_user["family_id"], "child")
    with_phone = [c for c in children if c.get("phone")]
    if not with_phone:
        await message.answer("Дети ещё не оставили номер телефона, но они уже получили сигнал и скоро позвонят 📞",
                             reply_markup=sos_menu())
        return
    await message.answer("📞 <b>Нажмите на карточку, чтобы позвонить:</b>")
    for c in with_phone:
        parts = c["full_name"].split(maxsplit=1)
        await bot.send_contact(message.chat.id, phone_number=c["phone"], first_name=parts[0],
                               last_name=parts[1] if len(parts) > 1 else None)


@router.message(F.text == t.BTN_SOS_OK)
async def sos_ok(message: Message, state: FSMContext, db: Database, reminders: ReminderService, db_user: dict) -> None:
    await state.clear()
    open_sos = await db.open_sos(db_user["id"])
    if open_sos and await db.resolve_sos(open_sos["id"], reminders.now()):
        await reminders.notify_children(
            db_user["family_id"],
            f"✅ <b>Отбой тревоги:</b> {html.escape(db_user['full_name'])} сообщил(а), что всё хорошо "
            f"({reminders.now():%H:%M}).",
            urgent=True,
        )
    await message.answer("🌷 Хорошо, что всё в порядке! Возвращаю обычное меню.", reply_markup=parent_menu())


# ------------------------------------------------ голосовой дневник самочувствия
async def _handle_parent_message(
    message: Message, state: FSMContext, db: Database, ai: AIService,
    reminders: ReminderService, db_user: dict, text: str, is_voice: bool,
) -> None:
    current = await state.get_state()
    in_sos = current == ParentInput.sos.state
    hint = "doctor_request" if current == ParentInput.doctor.state else (
        "checkin" if current == ParentInput.feeling.state else None
    )
    if not in_sos:
        await state.clear()
    a = await ai.analyze_checkin(text, hint)
    kind = "help" if in_sos else a["kind"]
    danger = danger_flags(a["vitals"])
    now = reminders.now()
    checkin_id = await db.add_checkin(
        db_user["family_id"], db_user["id"], text,
        a["mood_summary"] or ("Запрос записи к врачу" if kind == "doctor_request" else ""),
        now, kind=kind, tone=a["tone"], tone_note=a["tone_note"], symptoms=a["symptoms"], is_voice=is_voice,
    )
    await db.add_vitals(db_user["family_id"], db_user["id"], now, checkin_id, **a["vitals"])

    who = html.escape(db_user["full_name"])
    src = "🎙 голосом" if is_voice else "✍️ текстом"
    quote = f"«{html.escape(text)}»"
    if kind == "doctor_request":
        header = f"🏥 <b>Заявка на запись к врачу</b> от {who} ({src})"
    elif kind == "help":
        header = f"🆘 <b>Тревожное сообщение</b> от {who} ({src}) — рекомендуется срочно связаться!"
    else:
        header = f"💬 <b>Самочувствие</b> — {who} ({src})"
    if danger:  # опасные цифры — не ждём вечерней сводки
        header = (f"🚨 <b>Опасные показатели</b> — {who}: {html.escape(', '.join(danger))}. "
                  "Позвоните прямо сейчас!\n\n" + header)
    body = [header, quote]
    if a["details"] and a["details"] != text:
        body.append(f"📌 Суть: {html.escape(a['details'])}")
    facts = []
    v = a["vitals"]
    if v["systolic"]:
        facts.append(f"давление {v['systolic']}/{v['diastolic']}")
    if v["pulse"]:
        facts.append(f"пульс {v['pulse']}")
    if v["sugar"] is not None:
        facts.append(f"сахар {v['sugar']}")
    if v["temperature"] is not None:
        facts.append(f"температура {v['temperature']}")
    if facts:
        body.append("🩺 Показатели: " + ", ".join(facts))
    if a["symptoms"]:
        body.append("🤒 Жалобы: " + html.escape(", ".join(a["symptoms"])))
    tone_line = f"🎭 Тон: {tone_label(a['tone'])}"
    if a["tone_note"]:
        tone_line += f" — {html.escape(a['tone_note'])}"
    if a["mood_summary"]:
        body.append(f"🙂 Оценка: {html.escape(a['mood_summary'])}")
    body.append(tone_line)
    body.append(t.DISCLAIMER)
    await reminders.notify_children(db_user["family_id"], "\n\n".join(body), urgent=kind == "help" or bool(danger))

    if kind == "doctor_request":
        reply = "🏥 Передал детям вашу просьбу о записи к врачу. Они всё организуют 🌷"
    elif kind == "help":
        reply = "🆘 Я сообщил детям. Если вам очень плохо — звоните <b>103</b> или <b>112</b>."
    else:
        reply = f"Спасибо, {html.escape(first_name(db_user))}! Передал детям 🌷"
    if danger and kind != "help":
        reply = ("⚠️ <b>Эти цифры меня беспокоят</b>: " + html.escape(", ".join(danger)) + ".\n"
                 "Я уже сообщил детям, они скоро позвонят. Присядьте и отдохните.\n"
                 "Если плохо — сразу звоните <b>103</b> или <b>112</b>.")
    if is_voice:
        reply = f"Я услышал: <i>{quote}</i>\n\n" + reply
    await message.answer(reply, reply_markup=sos_menu() if in_sos else parent_menu())


@router.message(F.voice | F.audio)
async def voice(
    message: Message, state: FSMContext, db: Database, ai: AIService,
    reminders: ReminderService, bot: Bot, db_user: dict,
) -> None:
    if not ai.voice_enabled:
        await message.answer("Голосовые пока недоступны 😔 Пожалуйста, напишите текстом.")
        return
    buf = io.BytesIO()
    await bot.download(message.voice or message.audio, destination=buf)
    try:
        text = await ai.transcribe(buf.getvalue())
    except Exception:
        log.exception("Transcription failed")
        text = ""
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
