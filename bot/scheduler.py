"""Планировщик напоминаний и алгоритм эскалации (ТЗ, раздел 5).

Источник истины — SQLite. При старте все задачи APScheduler восстанавливаются из БД:
  * cron-задачи по расписанию каждого активного лекарства;
  * отложенные «мягкие» напоминания и эскалации по логам в статусе pending;
  * пропущенные из-за простоя напоминания (бот был выключен в T0, но окно T0+45 ещё не прошло);
  * ежедневная вечерняя сводка.
Поэтому перезапуск контейнера не теряет расписание.
"""
from __future__ import annotations

import html
import logging
from datetime import date, datetime, timedelta
from typing import Any

from aiogram import Bot
from aiogram.types import BufferedInputFile
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from . import texts as t
from .ai import AIService
from .config import Settings
from .db import Database, parse_dt
from .keyboards import taken_button

log = logging.getLogger(__name__)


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

    async def _send(self, chat_id: int, text: str, **kwargs: Any) -> None:
        try:
            await self.bot.send_message(chat_id, text, **kwargs)
        except Exception:
            log.exception("Failed to send message to %s", chat_id)

    async def notify_children(self, family_id: int, text: str) -> int:
        children = await self.db.family_members(family_id, "child")
        for c in children:
            await self._send(c["telegram_id"], text)
        return len(children)

    # -------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self.scheduler.start()
        await self.restore()

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def restore(self) -> None:
        meds = await self.db.all_active_medications()
        for med in meds:
            self.schedule_medication(med)

        now = self.now()
        # Логи pending — заново ставим мягкое напоминание / эскалацию.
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

        rt = self.settings.evening_report_time
        self.scheduler.add_job(
            self.evening_summary, CronTrigger(hour=rt.hour, minute=rt.minute, timezone=self.tz),
            id="evening_summary", replace_existing=True,
        )
        log.info(
            "Scheduler restored: %d medications, %d pending logs, %d catch-up reminders",
            len(meds), len(pending), caught_up,
        )

    # ------------------------------------------------------------- scheduling
    def schedule_medication(self, med: dict[str, Any]) -> None:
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

    # ------------------------------------------------------------------ jobs
    async def fire_reminder(self, med_id: int, hhmm: str) -> None:
        med = await self.db.get_medication(med_id)
        if not med or not med["active"]:
            return
        h, m = map(int, hhmm.split(":"))
        t0 = self.now().replace(hour=h, minute=m, second=0)
        row = await self.db.create_log(med_id, t0)
        if row["status"] != "pending":
            return  # уже обработан (например, повторный запуск)
        await self.send_reminder(row["id"], soft=False)
        self.schedule_followups(row["id"], t0)

    async def soft_remind(self, log_id: int) -> None:
        row = await self.db.get_log(log_id)
        if row and row["status"] == "pending":
            await self.send_reminder(log_id, soft=True)

    async def escalate(self, log_id: int) -> None:
        if not await self.db.mark_missed(log_id):
            return
        row = await self.db.get_log(log_id)
        if not row:
            return
        parents = await self.db.family_members(row["family_id"], "parent")
        names = ", ".join(p["full_name"] for p in parents) or "—"
        when = parse_dt(row["scheduled_time"]).strftime("%H:%M")
        await self.notify_children(
            row["family_id"],
            f"⚠️ <b>Внимание!</b> Родитель {html.escape(names)} не подтвердил приём препарата "
            f"<b>{html.escape(row['med_name'])}</b> в {when}. Рекомендуется связаться.",
        )

    async def send_reminder(self, log_id: int, soft: bool) -> None:
        row = await self.db.get_log(log_id)
        if not row:
            return
        parents = await self.db.family_members(row["family_id"], "parent")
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

    # ------------------------------------------------------------- reporting
    async def status_text(self, family_id: int, day: date | None = None) -> str:
        day = day or self.now().date()
        meds = await self.db.list_medications(family_id)
        logs = await self.db.logs_for_day(family_id, day)
        by_key = {(l["medication_id"], parse_dt(l["scheduled_time"]).strftime("%H:%M")): l for l in logs}
        now_hm = self.now().strftime("%H:%M") if day == self.now().date() else "23:59"
        lines = [f"📊 <b>Статус на {day.strftime('%d.%m.%Y')}</b>\n"]
        counts = {"taken": 0, "missed": 0, "pending": 0}
        rows: list[tuple[str, str]] = []
        for med in meds:
            for hhmm in med["schedule_times"]:
                entry = by_key.pop((med["id"], hhmm), None)
                if entry:
                    st = entry["status"]
                    counts[st] += 1
                    extra = ""
                    if st == "taken" and entry["responded_at"]:
                        extra = f" (в {parse_dt(entry['responded_at']).strftime('%H:%M')})"
                    rows.append((hhmm, f"{t.STATUS_ICONS[st]} {hhmm} — {html.escape(med['name'])}: {t.STATUS_NAMES[st]}{extra}"))
                elif hhmm > now_hm:
                    rows.append((hhmm, f"🕒 {hhmm} — {html.escape(med['name'])}: ещё не время"))
                else:
                    rows.append((hhmm, f"▫️ {hhmm} — {html.escape(med['name'])}: напоминание не отправлялось"))
        for entry in by_key.values():  # логи по удалённым/изменённым назначениям
            hm = parse_dt(entry["scheduled_time"]).strftime("%H:%M")
            st = entry["status"]
            counts[st] += 1
            rows.append((hm, f"{t.STATUS_ICONS[st]} {hm} — {html.escape(entry['med_name'])}: {t.STATUS_NAMES[st]}"))
        if not rows:
            return lines[0] + "\nЛекарства ещё не добавлены. Нажмите «➕ Добавить лекарства»."
        lines += [r for _, r in sorted(rows)]
        lines.append(
            f"\nИтого: ✅ {counts['taken']}  ❌ {counts['missed']}  ⏳ {counts['pending']}"
        )
        checkins = await self.db.checkins_for_day(family_id, day)
        if checkins:
            lines.append("\n🎙 <b>Самочувствие:</b>")
            for c in checkins:
                hm = parse_dt(c["created_at"]).strftime("%H:%M")
                summary = c["mood_summary"] or c["transcript_or_text"][:120]
                lines.append(f"• {hm} — {html.escape(summary)}")
        return "\n".join(lines)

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
            f"- {parse_dt(c['created_at']).strftime('%H:%M')}: {c['transcript_or_text']} (оценка: {c['mood_summary'] or '—'})"
            for c in checkins
        ) or "сообщений не было"
        summary = await self.ai.evening_report(
            ", ".join(p["full_name"] for p in parents) or "родитель", logs_text, checkins_text
        )
        parts = ["🌙 <b>Вечерняя сводка</b>"]
        if summary:
            parts.append(html.escape(summary))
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
