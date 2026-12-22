"""Планировщик напоминаний и алгоритм эскалации (ТЗ, раздел 5) + доставка уведомлений семье.

Источник истины — SQLite. При старте все задачи APScheduler восстанавливаются из БД:
  * cron-задачи по расписанию каждого активного лекарства;
  * отложенные «мягкие» напоминания и эскалации по логам в статусе pending;
  * пропущенные из-за простоя напоминания (бот был выключен в T0, но окно T0+45 ещё не прошло);
  * напоминания о будущих событиях (визитах к врачу);
  * ежедневная вечерняя сводка.
Поэтому перезапуск контейнера не теряет расписание.

Доставка: если к семье привязана Telegram-группа, сводки и заявки идут в группу;
экстренные алерты (пропуск, SOS) — и в группу, и каждому ребёнку в личку.
"""
from __future__ import annotations

import html
import logging
from datetime import date, datetime, timedelta
from typing import Any

from aiogram import Bot
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from . import texts as t
from .ai import NEGATIVE_TONES, TONES, AIService
from .config import Settings
from .db import Database, parse_dt
from .keyboards import sos_answer_button, taken_button

log = logging.getLogger(__name__)

EVENT_REMIND_BEFORE = timedelta(hours=2)


def tone_label(code: str) -> str:
    name, emoji = TONES.get(code, ("", ""))
    return f"{emoji} {name}".strip()


class ReminderService:
    def __init__(self, bot: Bot, db: Database, ai: AIService, settings: Settings) -> None:
        self.bot = bot
        self.db = db
        self.ai = ai
        self.settings = settings
        self.tz = settings.tz
        self.scheduler = AsyncIOScheduler(timezone=self.tz)

    # ------------------------------------------------------------------ utils
    def now(self) -> datetime:
        return datetime.now(self.tz).replace(microsecond=0)

    def _local(self, naive: datetime) -> datetime:
        return naive.replace(tzinfo=self.tz)

    async def _send(self, chat_id: int, text: str, **kwargs: Any) -> bool:
        try:
            await self.bot.send_message(chat_id, text, **kwargs)
            return True
        except Exception:
            log.exception("Failed to send message to %s", chat_id)
            return False

    async def notify_children(
        self,
        family_id: int,
        text: str,
        *,
        urgent: bool = False,
        reply_markup: InlineKeyboardMarkup | None = None,
        exclude_user_id: int | None = None,
    ) -> int:
        """Отправляет сообщение координаторам. Возвращает число доставок."""
        family = await self.db.get_family(family_id)
        group = family.get("group_chat_id") if family else None
        sent = 0
        if group and await self._send(group, text, reply_markup=reply_markup):
            sent += 1
        if urgent or not group:
            for c in await self.db.family_members(family_id, "child"):
                if c["id"] == exclude_user_id:
                    continue
                if await self._send(c["telegram_id"], text, reply_markup=reply_markup):
                    sent += 1
        return sent

    async def send_location_to_children(self, family_id: int, lat: float, lon: float) -> None:
        family = await self.db.get_family(family_id)
        targets = [family["group_chat_id"]] if family and family.get("group_chat_id") else []
        targets += [c["telegram_id"] for c in await self.db.family_members(family_id, "child")]
        for chat_id in targets:
            try:
                await self.bot.send_location(chat_id, latitude=lat, longitude=lon)
            except Exception:
                log.exception("Failed to send location to %s", chat_id)

    async def notify_parents(
        self, family_id: int, text: str, *, parent_id: int | None = None, **kwargs: Any
    ) -> None:
        """Пишет родителям семьи; с parent_id — только этому родителю."""
        for p in await self.parents_for(family_id, parent_id):
            await self._send(p["telegram_id"], text, **kwargs)

    async def parents_for(self, family_id: int, parent_id: int | None) -> list[dict[str, Any]]:
        """Кому относится лекарство: конкретному родителю или всем (parent_id = NULL)."""
        parents = await self.db.family_members(family_id, "parent")
        if parent_id is None:
            return parents
        return [p for p in parents if p["id"] == parent_id]

    # -------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self.scheduler.start()
        await self.restore()

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def restore(self) -> None:
        await self.finish_courses()
        meds = await self.db.all_active_medications()
        for med in meds:
            self.schedule_medication(med)

        now = self.now()
        pending = await self.db.pending_logs()
        for row in pending:
            self.schedule_followups(row["id"], self._local(parse_dt(row["scheduled_time"])))

        # Догоняем напоминания, пропущенные во время простоя бота.
        window = timedelta(minutes=self.settings.escalate_after_min)
        caught_up = 0
        for med in meds:
            for hhmm in med["schedule_times"]:
                h, m = map(int, hhmm.split(":"))
                t0 = now.replace(hour=h, minute=m, second=0)
                if t0 <= now < t0 + window and not await self.db.log_exists(med["id"], t0):
                    self.scheduler.add_job(
                        self.fire_reminder, DateTrigger(now + timedelta(seconds=3)),
                        args=[med["id"], hhmm], id=f"catchup:{med['id']}:{hhmm}", replace_existing=True,
                    )
                    caught_up += 1

        events = await self.db.upcoming_events(now)
        for ev in events:
            self.schedule_event(ev)

        self.scheduler.add_job(
            self.finish_courses, CronTrigger(hour=0, minute=5, timezone=self.tz),
            id="finish_courses", replace_existing=True,
        )
        rt = self.settings.evening_report_time
        self.scheduler.add_job(
            self.evening_summary, CronTrigger(hour=rt.hour, minute=rt.minute, timezone=self.tz),
            id="evening_summary", replace_existing=True,
        )
        log.info(
            "Scheduler restored: %d medications, %d pending logs, %d catch-up reminders, %d events",
            len(meds), len(pending), caught_up, len(events),
        )

    # ------------------------------------------------------------- scheduling
    def schedule_medication(self, med: dict[str, Any]) -> None:
        self.unschedule_medication(med["id"])  # при изменении времени старые задачи не должны остаться
        for hhmm in med["schedule_times"]:
            h, m = map(int, hhmm.split(":"))
            self.scheduler.add_job(
                self.fire_reminder,
                CronTrigger(hour=h, minute=m, timezone=self.tz),
                args=[med["id"], hhmm],
                id=f"med:{med['id']}:{hhmm}",
                replace_existing=True,
                misfire_grace_time=600,
                coalesce=True,
            )

    def unschedule_medication(self, med_id: int) -> None:
        for job in self.scheduler.get_jobs():
            if job.id.startswith(f"med:{med_id}:") or job.id.startswith(f"catchup:{med_id}:"):
                job.remove()

    def schedule_followups(self, log_id: int, t0: datetime) -> None:
        """T0+30 — мягкое напоминание, T0+45 — эскалация детям."""
        now = self.now()
        remind_at = t0 + timedelta(minutes=self.settings.remind_after_min)
        escalate_at = t0 + timedelta(minutes=self.settings.escalate_after_min)
        if remind_at > now:
            self.scheduler.add_job(
                self.soft_remind, DateTrigger(remind_at), args=[log_id],
                id=f"remind:{log_id}", replace_existing=True, misfire_grace_time=3600,
            )
        self.scheduler.add_job(
            self.escalate, DateTrigger(max(escalate_at, now + timedelta(seconds=5))), args=[log_id],
            id=f"escalate:{log_id}", replace_existing=True, misfire_grace_time=3600,
        )

    def cancel_followups(self, log_id: int) -> None:
        for job_id in (f"remind:{log_id}", f"escalate:{log_id}"):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)

    def schedule_event(self, ev: dict[str, Any]) -> None:
        at = self._local(parse_dt(ev["event_time"]))
        when = max(at - EVENT_REMIND_BEFORE, self.now() + timedelta(seconds=5))
        if at <= self.now():
            return
        self.scheduler.add_job(
            self.event_reminder, DateTrigger(when), args=[ev["id"]],
            id=f"event:{ev['id']}", replace_existing=True, misfire_grace_time=3600,
        )

    # ------------------------------------------------------------------ jobs
    async def fire_reminder(self, med_id: int, hhmm: str) -> None:
        med = await self.db.get_medication(med_id)
        if not med or not med["active"]:
            return
        if med.get("end_date") and self.now().date().isoformat() > med["end_date"]:
            await self.finish_course(med)  # ночная задача могла не успеть (бот был выключен)
            return
        h, m = map(int, hhmm.split(":"))
        t0 = self.now().replace(hour=h, minute=m, second=0)
        if await self.db.is_skipped(med_id, t0):
            log.info("Dose of %s at %s skipped by family", med["name"], t0)
            return
        row = await self.db.create_log(med_id, t0)
        if row["status"] != "pending":
            return  # уже обработан (например, повторный запуск)
        await self.send_reminder(row["id"], soft=False)
        self.schedule_followups(row["id"], t0)

    async def soft_remind(self, log_id: int) -> None:
        row = await self.db.get_log(log_id)
        if row and row["status"] == "pending":
            await self.send_reminder(log_id, soft=True)

    async def finish_courses(self) -> int:
        """Отключает лекарства, курс которых закончился вчера или раньше."""
        done = 0
        for med in await self.db.finished_courses(self.now().date()):
            await self.finish_course(med)
            done += 1
        return done

    async def finish_course(self, med: dict[str, Any]) -> None:
        await self.db.deactivate_medication(med["id"])
        self.unschedule_medication(med["id"])
        end = date.fromisoformat(med["end_date"])
        name = html.escape(med["name"])
        log.info("Course of %s (id=%s) finished on %s", med["name"], med["id"], end)
        await self.notify_children(
            med["family_id"],
            f"🏁 <b>Курс завершён:</b> {name} (последний день — {end:%d.%m}). Напоминания отключены.\n"
            "Если врач продлил приём — добавьте лекарство заново.",
        )
        await self.notify_parents(
            med["family_id"],
            f"🏁 <b>{name}</b> больше принимать не нужно — курс закончился {end:%d.%m} 🌷",
            parent_id=med.get("parent_id"),
        )

    async def escalate(self, log_id: int) -> None:
        if not await self.db.mark_missed(log_id):
            return
        row = await self.db.get_log(log_id)
        if not row:
            return
        parents = await self.parents_for(row["family_id"], row["parent_id"])
        names = ", ".join(p["full_name"] for p in parents) or "—"
        when = parse_dt(row["scheduled_time"]).strftime("%H:%M")
        await self.notify_children(
            row["family_id"],
            f"⚠️ <b>Внимание!</b> Родитель {html.escape(names)} не подтвердил приём препарата "
            f"<b>{html.escape(row['med_name'])}</b> в {when}. Рекомендуется связаться.",
            urgent=True,
        )

    async def event_reminder(self, event_id: int) -> None:
        ev = await self.db.get_event(event_id)
        if not ev or not await self.db.mark_event_reminded(event_id):
            return
        at = parse_dt(ev["event_time"])
        await self.notify_parents(
            ev["family_id"],
            f"📅 <b>НАПОМИНАНИЕ</b>\n\nСегодня в <b>{at:%H:%M}</b>: <b>{html.escape(ev['title'])}</b>.\n"
            "Возьмите паспорт, полис и список лекарств 🌷",
        )
        await self.notify_children(
            ev["family_id"], f"📅 Через 2 часа ({at:%H:%M}): {html.escape(ev['title'])}. Родителю напомнил."
        )

    async def send_reminder(self, log_id: int, soft: bool) -> None:
        row = await self.db.get_log(log_id)
        if not row:
            return
        parents = await self.parents_for(row["family_id"], row["parent_id"])
        if not parents:
            log.warning("Family %s has no parent to remind", row["family_id"])
            return
        dose = f" ({row['dosage']})" if row["dosage"] else ""
        instr = f", {row['instructions']}" if row["instructions"] else ""
        for p in parents:
            first = p["full_name"].split()[0]
            if soft:
                speech = f"{first}, напоминаю: пожалуйста, примите {row['med_name']}{instr}. И нажмите зелёную кнопку."
                text = (
                    f"🔔 <b>{html.escape(first)}, напоминаю ещё раз</b>\n\n"
                    f"💊 <b>{html.escape(row['med_name'].upper())}</b>{html.escape(dose)}\n"
                    f"{html.escape(row['instructions'])}\n\n"
                    "Когда выпьете — нажмите кнопку ниже 👇"
                )
            else:
                speech = f"{first}, время принимать {row['med_name']}{instr}."
                text = (
                    f"⏰ <b>{html.escape(first.upper())}, ВРЕМЯ ПРИНЯТЬ ЛЕКАРСТВО</b>\n\n"
                    f"💊 <b>{html.escape(row['med_name'].upper())}</b>{html.escape(dose)}\n"
                    f"📌 <b>{html.escape(row['instructions'] or 'как назначил врач')}</b>\n\n"
                    "Когда выпьете — нажмите кнопку ниже 👇"
                )
            await self._send(p["telegram_id"], text, reply_markup=taken_button(log_id))
            audio = await self.ai.tts(speech)
            if audio:
                try:
                    await self.bot.send_voice(
                        p["telegram_id"], BufferedInputFile(audio, filename="reminder.ogg"),
                        reply_markup=taken_button(log_id),
                    )
                except Exception:
                    log.exception("Failed to send voice reminder")

    # ------------------------------------------------------------------- SOS
    async def trigger_sos(self, user: dict[str, Any]) -> tuple[int, int]:
        """«Кнопка жизни»: фиксирует вызов, поднимает тревогу у детей, шлёт памятку для звонка."""
        now = self.now()
        sos_id = await self.db.add_sos(user["family_id"], user["id"], now)
        sent = await self.notify_children(
            user["family_id"],
            f"🆘 <b>СРОЧНО!</b> {html.escape(user['full_name'])} нажал(а) кнопку «Срочно детям» "
            f"в {now:%H:%M}. Позвоните как можно скорее!\n\n"
            "📍 Я попросил поделиться геопозицией — пришлю, как только она придёт.",
            urgent=True,
            reply_markup=sos_answer_button(sos_id),
        )
        meds = [m["name"] for m in await self.db.list_medications(user["family_id"], parent_id=user["id"])]
        recent = [
            c["transcript_or_text"][:150]
            for c in (await self.db.checkins_between(user["family_id"], now.date() - timedelta(days=2), now.date()))[-3:]
        ]
        script = await self.ai.sos_call_script(user["full_name"], meds, recent)
        await self.notify_children(
            user["family_id"], "📞 <b>Памятка для звонка</b>\n\n" + html.escape(script), urgent=True
        )
        return sos_id, sent

    # ------------------------------------------------------------- reporting
    async def owner_labels(self, family_id: int) -> dict[int | None, str]:
        """Подписи «(Мария)» к лекарствам — только если в семье больше одного родителя."""
        parents = await self.db.family_members(family_id, "parent")
        if len(parents) < 2:
            return {}
        return {p["id"]: f" ({html.escape(p['full_name'].split()[0])})" for p in parents}

    async def status_text(self, family_id: int, day: date | None = None) -> str:
        day = day or self.now().date()
        meds = await self.db.list_medications(family_id)
        logs = await self.db.logs_for_day(family_id, day)
        skips = {(s["medication_id"], parse_dt(s["scheduled_time"]).strftime("%H:%M"))
                 for s in await self.db.skips_for_day(family_id, day)}
        owners = await self.owner_labels(family_id)
        by_key = {(l["medication_id"], parse_dt(l["scheduled_time"]).strftime("%H:%M")): l for l in logs}
        now_hm = self.now().strftime("%H:%M") if day == self.now().date() else "23:59"
        lines = [f"📊 <b>Статус на {day.strftime('%d.%m.%Y')}</b>\n"]
        counts = {"taken": 0, "missed": 0, "pending": 0}
        rows: list[tuple[str, str]] = []
        for med in meds:
            for hhmm in med["schedule_times"]:
                entry = by_key.pop((med["id"], hhmm), None)
                name = html.escape(med["name"]) + owners.get(med.get("parent_id"), "")
                if entry:
                    st = entry["status"]
                    counts[st] += 1
                    extra = ""
                    if st == "taken" and entry["responded_at"]:
                        extra = f" (в {parse_dt(entry['responded_at']).strftime('%H:%M')})"
                    rows.append((hhmm, f"{t.STATUS_ICONS[st]} {hhmm} — {name}: {t.STATUS_NAMES[st]}{extra}"))
                elif (med["id"], hhmm) in skips:
                    rows.append((hhmm, f"⏭ {hhmm} — {name}: отменено семьёй"))
                elif hhmm > now_hm:
                    rows.append((hhmm, f"🕒 {hhmm} — {name}: ещё не время"))
                else:
                    rows.append((hhmm, f"▫️ {hhmm} — {name}: напоминание не отправлялось"))
        for entry in by_key.values():  # логи по удалённым/изменённым назначениям
            hm = parse_dt(entry["scheduled_time"]).strftime("%H:%M")
            st = entry["status"]
            counts[st] += 1
            rows.append((hm, f"{t.STATUS_ICONS[st]} {hm} — {html.escape(entry['med_name'])}: {t.STATUS_NAMES[st]}"))
        if not rows:
            return lines[0] + "\nЛекарства ещё не добавлены. Нажмите «➕ Добавить лекарства»."
        lines += [r for _, r in sorted(rows)]
        lines.append(f"\nИтого: ✅ {counts['taken']}  ❌ {counts['missed']}  ⏳ {counts['pending']}")
        checkins = await self.db.checkins_for_day(family_id, day)
        if checkins:
            lines.append("\n🎙 <b>Самочувствие:</b>")
            for c in checkins:
                hm = parse_dt(c["created_at"]).strftime("%H:%M")
                summary = c["mood_summary"] or c["transcript_or_text"][:120]
                tone = f" · {tone_label(c['tone'])}" if c["tone"] else ""
                lines.append(f"• {hm} — {html.escape(summary)}{tone}")
        events = await self.db.events_between(family_id, day, day + timedelta(days=1))
        if events:
            lines.append("\n📅 <b>События:</b>")
            for e in events:
                lines.append(f"• {parse_dt(e['event_time']):%d.%m %H:%M} — {html.escape(e['title'])}")
        return "\n".join(lines)

    async def tone_insight(self, family_id: int, day: date) -> tuple[str, str]:
        """Сравнивает сегодняшний тон с прошлой неделей. Возвращает (пометка, описание базы)."""
        today = [c for c in await self.db.checkins_for_day(family_id, day) if c["tone"]]
        baseline = await self.db.tone_baseline(family_id, day)
        base_total = sum(baseline.values())
        base_text = ", ".join(f"{TONES[k][0]} ({v})" for k, v in sorted(baseline.items(), key=lambda x: -x[1]) if k in TONES)
        if not today:
            return "", base_text
        neg_today = [c for c in today if c["tone"] in NEGATIVE_TONES]
        neg_share_base = (sum(v for k, v in baseline.items() if k in NEGATIVE_TONES) / base_total) if base_total else 0
        if neg_today and len(neg_today) / len(today) > neg_share_base + 0.2:
            main = max({c["tone"] for c in neg_today}, key=lambda k: sum(1 for c in neg_today if c["tone"] == k))
            symptoms = sorted({s for c in today for s in c["symptoms"]})
            note = {
                "tired": "Сегодня в сообщениях больше усталости, чем обычно",
                "anxious": "Сегодня в сообщениях больше тревоги, чем обычно",
                "sad": "Сегодня настроение грустнее, чем обычно",
                "irritated": "Сегодня больше раздражения, чем обычно",
                "confused": "Сегодня в сообщениях заметна растерянность — стоит уточнить, всё ли в порядке",
            }[main]
            if not base_total:  # сравнивать не с чем — просто констатируем
                note = note.replace("больше усталости, чем обычно", "заметна усталость").replace(
                    "больше тревоги, чем обычно", "заметна тревога").replace(
                    "грустнее, чем обычно", "грустное").replace("больше раздражения, чем обычно", "заметно раздражение")
            if symptoms:
                note += ", жалобы: " + ", ".join(symptoms)
            return note + ".", base_text
        return "", base_text

    async def build_report(self, family_id: int, day: date | None = None) -> str:
        day = day or self.now().date()
        status = await self.status_text(family_id, day)
        logs = await self.db.logs_for_day(family_id, day)
        checkins = await self.db.checkins_for_day(family_id, day)
        parents = await self.db.family_members(family_id, "parent")
        logs_text = "\n".join(
            f"- {parse_dt(l['scheduled_time']).strftime('%H:%M')} {l['med_name']}: {t.STATUS_NAMES[l['status']]}"
            for l in logs
        ) or "нет запланированных приёмов"
        checkins_text = "\n".join(
            f"- {parse_dt(c['created_at']).strftime('%H:%M')}: {c['transcript_or_text']} "
            f"(оценка: {c['mood_summary'] or '—'}; тон: {TONES.get(c['tone'], ('—',))[0]}"
            f"{'; ' + c['tone_note'] if c['tone_note'] else ''}; симптомы: {', '.join(c['symptoms']) or 'нет'})"
            for c in checkins
        ) or "сообщений не было"
        note, base_text = await self.tone_insight(family_id, day)
        summary = await self.ai.evening_report(
            ", ".join(p["full_name"] for p in parents) or "родитель", logs_text, checkins_text, base_text
        )
        parts = ["🌙 <b>Вечерняя сводка</b>"]
        if summary:
            parts.append(html.escape(summary))
        if note:
            parts.append(f"🎭 <b>Эмоциональный тон:</b> {html.escape(note)}")
        parts += [status, t.DISCLAIMER]
        return "\n\n".join(parts)

    async def evening_summary(self) -> None:
        for fam in await self.db.all_families():
            if not await self.db.family_members(fam["id"], "child"):
                continue
            if not await self.db.list_medications(fam["id"]) and not await self.db.checkins_for_day(
                fam["id"], self.now().date()
            ):
                continue
            try:
                report = await self.build_report(fam["id"])
                await self.notify_children(fam["id"], report)
            except Exception:
                log.exception("Evening summary failed for family %s", fam["id"])
