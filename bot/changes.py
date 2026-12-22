"""Изменения расписания по свободному тексту («завтра отмени утренний приём мочегонного»).

Поток: текст → ИИ превращает его в список действий → превью с кнопками
«Применить / Отмена» → любой координатор семьи подтверждает → изменения в БД и планировщике.
Используется и в личном чате ребёнка, и в семейной группе.
"""
from __future__ import annotations

import html
from datetime import datetime
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from .ai import AIService
from .db import Database
from .keyboards import change_actions
from .scheduler import ReminderService

router = Router(name="changes")


def describe(
    action: dict[str, Any], meds: dict[int, dict[str, Any]], parents: dict[int, str] | None = None
) -> str:
    med = meds.get(action.get("medication_id", -1))
    name = html.escape(med["name"]) if med else ""
    t = action["type"]
    if t == "skip_dose":
        d = datetime.strptime(action["date"], "%Y-%m-%d")
        return f"⏭ Разово отменить <b>{name}</b> {d:%d.%m} в {action['time']}"
    if t == "set_times":
        return f"🕒 <b>{name}</b>: новое время {', '.join(action['times'])}"
    if t == "set_dosage":
        return f"💊 <b>{name}</b>: дозировка {html.escape(action['dosage'])}"
    if t == "set_instructions":
        return f"📌 <b>{name}</b>: {html.escape(action['instructions'])}"
    if t == "remove_medication":
        return f"🗑 Удалить <b>{name}</b> из расписания"
    if t == "add_medication":
        whom = (parents or {}).get(action.get("parent_id"))
        return (f"➕ Добавить <b>{html.escape(action['name'])}</b> {html.escape(action['dosage'])} "
                f"в {', '.join(action['times'])}" + (f" (для: {html.escape(whom)})" if whom else ""))
    if t == "add_event":
        d = datetime.strptime(action["datetime"], "%Y-%m-%d %H:%M")
        return f"📅 Событие {d:%d.%m в %H:%M}: <b>{html.escape(action['title'])}</b> (напомню родителю за 2 часа)"
    return "?"


async def propose(
    message: Message, db: Database, ai: AIService, reminders: ReminderService, user: dict, text: str
) -> None:
    """Разбирает текст и показывает превью изменений с кнопками подтверждения."""
    if not ai.enabled:
        await message.reply("Изменение расписания текстом работает только с ключом OpenAI. "
                            "Пока можно удалить и добавить лекарство заново через «📋 Список лекарств».")
        return
    meds = await db.list_medications(user["family_id"])
    parents = await db.family_members(user["family_id"], "parent")
    wait = await message.reply("⏳ Разбираю просьбу…")
    try:
        result = await ai.interpret_command(text, meds, reminders.now(), parents)
    except Exception as e:
        await wait.edit_text(f"😔 Не получилось разобрать: {html.escape(str(e))}")
        return
    actions = result["actions"]
    if not actions:
        await wait.edit_text("🤔 " + html.escape(result["reply"] or "Не понял, что нужно изменить. Уточните, пожалуйста."))
        return
    change_id = await db.add_pending_change(user["family_id"], user["id"], {"actions": actions}, reminders.now())
    by_id = {m["id"]: m for m in meds}
    names = _first_names(parents)
    lines = ["✏️ <b>Предлагаю изменить расписание:</b>\n"] + [describe(a, by_id, names) for a in actions]
    lines.append("\nПодтвердить может любой координатор семьи.")
    await wait.edit_text("\n".join(lines), reply_markup=change_actions(change_id))


def _first_names(parents: list[dict[str, Any]]) -> dict[int, str]:
    return {p["id"]: p["full_name"].split()[0] for p in parents}


async def apply_actions(
    db: Database, reminders: ReminderService, family_id: int, actions: list[dict[str, Any]]
) -> list[str]:
    meds = {m["id"]: m for m in await db.list_medications(family_id)}
    parents = await db.family_members(family_id, "parent")
    names = _first_names(parents)
    done: list[str] = []
    for a in actions:
        mid = a.get("medication_id")
        if "medication_id" in a and mid not in meds:
            continue  # лекарство успели удалить
        if a.get("parent_id") is not None and a["parent_id"] not in names:
            a = {**a, "parent_id": None}  # родитель покинул семью — лекарство для всех
        text = describe(a, meds, names)
        t = a["type"]
        if t == "skip_dose":
            h, m = map(int, a["time"].split(":"))
            at = datetime.strptime(a["date"], "%Y-%m-%d").replace(hour=h, minute=m)
            await db.add_skip(mid, at, "по решению семьи")
        elif t == "set_times":
            await db.update_medication(mid, schedule_times=a["times"])
        elif t == "set_dosage":
            await db.update_medication(mid, dosage=a["dosage"])
        elif t == "set_instructions":
            await db.update_medication(mid, instructions=a["instructions"])
        elif t == "remove_medication":
            await db.deactivate_medication(mid)
            reminders.unschedule_medication(mid)
        elif t == "add_medication":
            mid = await db.add_medication(
                family_id, a["name"], a["dosage"], a["times"], a["instructions"], parent_id=a.get("parent_id")
            )
        elif t == "add_event":
            at = datetime.strptime(a["datetime"], "%Y-%m-%d %H:%M")
            ev_id = await db.add_event(family_id, a["title"], at)
            reminders.schedule_event(await db.get_event(ev_id))
        if t in {"set_times", "add_medication"}:
            med = await db.get_medication(mid)
            if med:
                reminders.schedule_medication(med)
        done.append(text)
    return done


@router.callback_query(F.data.startswith("chg:"))
async def on_change(cb: CallbackQuery, db: Database, reminders: ReminderService, db_user: dict | None) -> None:
    _, verdict, raw_id = cb.data.split(":")
    change = await db.get_pending_change(int(raw_id))
    if not change:
        await cb.answer("Уже обработано", show_alert=True)
        return
    if not db_user or db_user["role"] != "child" or db_user["family_id"] != change["family_id"]:
        await cb.answer("Подтвердить может только координатор этой семьи", show_alert=True)
        return
    change = await db.pop_pending_change(change["id"])
    if not change:
        await cb.answer("Уже обработано", show_alert=True)
        return
    who = html.escape(db_user["full_name"])
    if verdict == "no":
        await cb.message.edit_text(cb.message.html_text + f"\n\n❌ Отменено ({who}).")
        await cb.answer("Отменено")
        return
    done = await apply_actions(db, reminders, change["family_id"], change["payload"]["actions"])
    await cb.message.edit_text(
        cb.message.html_text.split("\n\nПодтвердить может")[0] + f"\n\n✅ <b>Применено</b> ({who}): {len(done)} изм."
    )
    await cb.answer("Готово")
    if done:  # родителю — коротко и простыми словами
        await reminders.notify_parents(
            change["family_id"],
            "📝 <b>Дети обновили ваше расписание:</b>\n\n" + "\n".join(done)
            + "\n\nЯ сам напомню, когда нужно 🌷",
        )
