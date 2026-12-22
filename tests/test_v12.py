"""Тесты v1.2: лекарства у каждого родителя, опасные показатели, автозавершение курса."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bot.ai import danger_flags, extract_vitals, normalize_actions, parse_duration_days
from bot.changes import apply_actions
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
    settings = Settings(bot_token="x", openai_api_key=None, db_path=str(tmp_path / "t.db"), tz=TZ)
    db = Database(settings.db_path)
    await db.connect()
    bot = FakeBot()
    svc = ReminderService(bot, db, None, settings)  # type: ignore[arg-type]
    svc.ai = type("NoAI", (), {"tts": staticmethod(lambda *_: _none())})()
    fam = await db.create_family("Семья Тест")
    child = await db.upsert_user(1, "Иван Петров", "child", fam["id"])
    mom = await db.upsert_user(2, "Мария Петрова", "parent", fam["id"])
    dad = await db.upsert_user(3, "Пётр Петров", "parent", fam["id"])
    yield {"db": db, "bot": bot, "svc": svc, "fam": fam, "child": child, "mom": mom, "dad": dad}
    svc.shutdown()
    await db.close()


async def _none():
    return None


def _to(bot: FakeBot, tg_id: int) -> list[str]:
    return [t for c, t in bot.sent if c == tg_id]


# --------------------------------------------- 1. лекарства у каждого родителя
async def test_reminder_goes_only_to_its_parent(env):
    db, svc, bot = env["db"], env["svc"], env["bot"]
    mid = await db.add_medication(env["fam"]["id"], "Аспирин", "100мг", ["09:00"], parent_id=env["mom"]["id"])
    row = await db.create_log(mid, datetime(2026, 12, 1, 9, 0))
    await svc.send_reminder(row["id"], soft=False)
    assert any("АСПИРИН" in t for t in _to(bot, 2))
    assert _to(bot, 3) == []  # папе мамин аспирин не напоминаем


async def test_shared_medication_reminds_all_parents(env):
    db, svc, bot = env["db"], env["svc"], env["bot"]
    mid = await db.add_medication(env["fam"]["id"], "Витамин D", "1 капс", ["09:00"])
    row = await db.create_log(mid, datetime(2026, 12, 1, 9, 0))
    await svc.send_reminder(row["id"], soft=False)
    assert _to(bot, 2) and _to(bot, 3)


async def test_escalation_names_the_right_parent(env):
    db, svc, bot = env["db"], env["svc"], env["bot"]
    mid = await db.add_medication(env["fam"]["id"], "Бисопролол", "2,5мг", ["08:00"], parent_id=env["dad"]["id"])
    row = await db.create_log(mid, datetime(2026, 12, 1, 8, 0))
    await svc.escalate(row["id"])
    alert = _to(bot, 1)[-1]
    assert "Пётр Петров" in alert and "Мария" not in alert


async def test_parent_sees_only_own_and_shared_meds(env):
    db, fam = env["db"], env["fam"]["id"]
    await db.add_medication(fam, "Аспирин", "", ["09:00"], parent_id=env["mom"]["id"])
    await db.add_medication(fam, "Бисопролол", "", ["08:00"], parent_id=env["dad"]["id"])
    await db.add_medication(fam, "Витамин D", "", ["10:00"])
    mom = {m["name"] for m in await db.list_medications(fam, parent_id=env["mom"]["id"])}
    assert mom == {"Аспирин", "Витамин D"}
    assert len(await db.list_medications(fam)) == 3  # детям — все


async def test_status_labels_owner_when_two_parents(env):
    db, svc, fam = env["db"], env["svc"], env["fam"]["id"]
    await db.add_medication(fam, "Аспирин", "", ["23:59"], parent_id=env["mom"]["id"])
    text = await svc.status_text(fam)
    assert "Аспирин (Мария)" in text


def test_command_keeps_only_known_parent():
    acts = [
        {"type": "add_medication", "name": "Аспирин", "times": ["09:00"], "parent_id": 2},
        {"type": "add_medication", "name": "Омепразол", "times": ["20:00"], "parent_id": 99},
    ]
    out = normalize_actions(acts, set(), {2, 3})
    assert out[0]["parent_id"] == 2 and out[1]["parent_id"] is None


async def test_text_command_adds_med_for_parent(env):
    db, svc, fam = env["db"], env["svc"], env["fam"]["id"]
    done = await apply_actions(db, svc, fam, [{
        "type": "add_medication", "name": "Аторвастатин", "dosage": "20мг", "times": ["21:00"],
        "instructions": "", "parent_id": env["dad"]["id"],
    }])
    assert "для: Пётр" in done[0]
    med = (await db.list_medications(fam))[0]
    assert med["parent_id"] == env["dad"]["id"]


# ----------------------------------------------------- 2. опасные показатели
@pytest.mark.parametrize("text, expected", [
    ("давление 190 на 110", ["очень высокое давление 190/110"]),
    ("давление 85 на 50", ["низкое давление 85/50"]),
    ("пульс 130", ["пульс 130"]),
    ("сахар 2,8", ["сахар 2,8"]),
    ("температура 39,4", ["температура 39,4"]),
    ("давление 135 на 85, пульс 72, сахар 6,1", []),
])
def test_danger_flags(text, expected):
    assert danger_flags(extract_vitals(text)) == expected


# ---------------------------------------------------- 3. автозавершение курса
@pytest.mark.parametrize("text, days", [
    ("14 дней", 14), ("10 дн.", 10), ("2 недели", 14), ("1 мес", 30), ("неделю", 7),
    ("постоянно", None), ("", None), (None, None), ("длительно", None),
])
def test_parse_duration_days(text, days):
    assert parse_duration_days(text) == days


async def test_finished_course_is_switched_off(env):
    db, svc, bot, fam = env["db"], env["svc"], env["bot"], env["fam"]["id"]
    yesterday = svc.now().date() - timedelta(days=1)
    tomorrow = svc.now().date() + timedelta(days=1)
    old = await db.add_medication(fam, "Амоксициллин", "500мг", ["09:00"], parent_id=env["mom"]["id"], end_date=yesterday)
    live = await db.add_medication(fam, "Омепразол", "20мг", ["20:00"], end_date=tomorrow)
    svc.schedule_medication(await db.get_medication(old))
    assert await svc.finish_courses() == 1
    assert {m["id"] for m in await db.list_medications(fam)} == {live}
    assert not [j for j in svc.scheduler.get_jobs() if j.id.startswith(f"med:{old}:")]
    assert any("Курс завершён" in t and "Амоксициллин" in t for t in _to(bot, 1))
    assert any("Амоксициллин" in t for t in _to(bot, 2)) and _to(bot, 3) == []


async def test_reminder_after_course_end_finishes_instead(env):
    db, svc, bot, fam = env["db"], env["svc"], env["bot"], env["fam"]["id"]
    mid = await db.add_medication(fam, "Амоксициллин", "", ["09:00"], end_date=svc.now().date() - timedelta(days=2))
    await svc.fire_reminder(mid, "09:00")
    assert not any("ВРЕМЯ ПРИНЯТЬ" in t for _, t in bot.sent)
    assert (await db.get_medication(mid))["active"] == 0


async def test_last_day_of_course_still_reminds(env):
    db, svc, bot, fam = env["db"], env["svc"], env["bot"], env["fam"]["id"]
    now = svc.now()
    mid = await db.add_medication(fam, "Амоксициллин", "", [now.strftime("%H:%M")], end_date=now.date())
    await svc.fire_reminder(mid, now.strftime("%H:%M"))
    assert any("ВРЕМЯ ПРИНЯТЬ" in t for _, t in bot.sent)


# ------------------------------------------------- миграция базы v1.1 → v1.2
async def test_v11_database_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE families (id INTEGER PRIMARY KEY, name TEXT, invite_code TEXT UNIQUE);
        CREATE TABLE medications (id INTEGER PRIMARY KEY AUTOINCREMENT, family_id INTEGER, name TEXT,
            dosage TEXT DEFAULT '', schedule_times TEXT DEFAULT '[]', instructions TEXT DEFAULT '',
            compatibility_notes TEXT DEFAULT '', active INTEGER DEFAULT 1);
        INSERT INTO families VALUES (1, 'Старая', 'ABC123');
        INSERT INTO medications (family_id, name, schedule_times) VALUES (1, 'Аспирин', '["09:00"]');
    """)
    con.close()
    db = Database(str(path))
    await db.connect()
    med = (await db.list_medications(1))[0]
    assert med["parent_id"] is None and med["end_date"] is None
    assert (await db.list_medications(1, parent_id=7))[0]["name"] == "Аспирин"  # общее — видно всем
    assert await db.finished_courses(date(2030, 1, 1)) == []
    await db.close()
