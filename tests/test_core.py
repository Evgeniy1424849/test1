"""Тесты БД, разбора рецептов и алгоритма эскалации (без Telegram и OpenAI)."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from bot.ai import AIService, fallback_parse, normalize_medications
from bot.config import Settings
from bot.db import Database
from bot.scheduler import ReminderService

TZ = ZoneInfo("Europe/Moscow")


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))

    async def send_voice(self, chat_id, voice, **kwargs):
        self.sent.append((chat_id, "<voice>"))


@pytest.fixture
async def env(tmp_path):
    settings = Settings(bot_token="x", openai_api_key=None, db_path=str(tmp_path / "t.db"), tz=TZ,
                        evening_report_time=time(21, 0))
    db = Database(settings.db_path)
    await db.connect()
    bot = FakeBot()
    svc = ReminderService(bot, db, AIService(settings), settings)  # type: ignore[arg-type]
    fam = await db.create_family("Семья Тест")
    child = await db.upsert_user(1, "Иван Петров", "child", fam["id"])
    parent = await db.upsert_user(2, "Мария Петрова", "parent", fam["id"])
    yield {"db": db, "bot": bot, "svc": svc, "fam": fam, "child": child, "parent": parent}
    svc.shutdown()
    await db.close()


def test_fallback_parse():
    res = fallback_parse("Аспирин 100мг утром после еды, Омепразол вечером до еды, Витамин D в 13:30")
    names = [m["name"] for m in res["medications"]]
    assert names == ["Аспирин", "Омепразол", "Витамин D"]
    first = res["medications"][0]
    assert (first["name"], first["dosage"], first["times"], first["instructions"]) == ("Аспирин", "100мг", ["09:00"], "после еды")
    assert res["medications"][1]["times"] == ["20:00"]
    assert res["medications"][2]["times"] == ["13:30"]


def test_normalize_drops_garbage():
    res = normalize_medications({"medications": [{"name": "", "times": []}, {"name": "X", "times": ["9:00", "bad"]}]})
    assert len(res["medications"]) == 1
    m = res["medications"][0]
    assert (m["name"], m["dosage"], m["times"], m["instructions"], m["needs_check"]) == ("X", "", ["09:00"], "", False)


async def test_invite_code_lookup(env):
    db, fam = env["db"], env["fam"]
    assert len(fam["invite_code"]) == 6
    assert (await db.get_family_by_code(fam["invite_code"].lower()))["id"] == fam["id"]
    assert await db.get_family_by_code("NOPE00") is None


async def test_reminder_taken_flow(env):
    db, svc, bot = env["db"], env["svc"], env["bot"]
    svc.scheduler.start()
    med_id = await db.add_medication(env["fam"]["id"], "Омепразол", "20мг", ["09:00"], "до еды")
    await svc.fire_reminder(med_id, "09:00")
    assert any(cid == 2 and "ОМЕПРАЗОЛ" in txt for cid, txt in bot.sent)
    logs = await db.logs_for_day(env["fam"]["id"], svc.now().date())
    assert logs[0]["status"] == "pending"
    # повторный запуск не плодит дубликатов
    await svc.fire_reminder(med_id, "09:00")
    assert len(await db.logs_for_day(env["fam"]["id"], svc.now().date())) == 1

    assert await db.mark_taken(logs[0]["id"], svc.now())
    bot.sent.clear()
    await svc.escalate(logs[0]["id"])
    assert bot.sent == []  # принято — эскалации нет


async def test_escalation_to_children(env):
    db, svc, bot = env["db"], env["svc"], env["bot"]
    med_id = await db.add_medication(env["fam"]["id"], "Аспирин", "100мг", ["09:00"])
    t0 = svc.now().replace(hour=9, minute=0, second=0)
    row = await db.create_log(med_id, t0)

    await svc.soft_remind(row["id"])
    assert any(cid == 2 and "напоминаю ещё раз" in txt for cid, txt in bot.sent)

    bot.sent.clear()
    await svc.escalate(row["id"])
    assert len(bot.sent) == 1
    cid, txt = bot.sent[0]
    assert cid == 1 and "не подтвердил приём препарата" in txt and "Аспирин" in txt and "09:00" in txt
    assert (await db.get_log(row["id"]))["status"] == "missed"
    # повторная эскалация не дублирует алерт
    await svc.escalate(row["id"])
    assert len(bot.sent) == 1


async def test_restore_after_restart(env):
    db, svc = env["db"], env["svc"]
    now = svc.now()
    med_id = await db.add_medication(env["fam"]["id"], "Эналаприл", "10мг", ["08:00", "20:00"])
    row = await db.create_log(med_id, now - timedelta(minutes=10))
    svc.scheduler.start(paused=True)
    await svc.restore()
    ids = {j.id for j in svc.scheduler.get_jobs()}
    assert {f"med:{med_id}:08:00", f"med:{med_id}:20:00", "evening_summary"} <= ids
    assert f"remind:{row['id']}" in ids and f"escalate:{row['id']}" in ids

    svc.unschedule_medication(med_id)
    assert not any(j.id.startswith(f"med:{med_id}:") for j in svc.scheduler.get_jobs())


async def test_status_and_report(env):
    db, svc = env["db"], env["svc"]
    med_id = await db.add_medication(env["fam"]["id"], "Аспирин", "100мг", ["00:00"])
    row = await db.create_log(med_id, svc.now().replace(hour=0, minute=0, second=0))
    await db.mark_taken(row["id"], svc.now())
    await db.add_checkin(env["fam"]["id"], env["parent"]["id"], "Давление 120 на 80", "Хорошо", svc.now())
    status = await svc.status_text(env["fam"]["id"])
    assert "✅" in status and "Аспирин" in status and "Хорошо" in status
    report = await svc.build_report(env["fam"]["id"])
    assert "не заменяет очную консультацию врача" in report
