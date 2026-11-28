"""Тесты функций v1.1: фото-рецепты, SOS, PDF для врача, групповой режим, тон голосовых."""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from bot.ai import (
    AIService, extract_vitals, heuristic_tone, normalize_actions, normalize_medications,
)
from bot.changes import apply_actions
from bot.config import Settings
from bot.db import Database
from bot.report import build_doctor_report
from bot.scheduler import ReminderService

TZ = ZoneInfo("Europe/Moscow")


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.locations: list[tuple[int, float, float]] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))

    async def send_voice(self, chat_id, voice, **kwargs):
        self.sent.append((chat_id, "<voice>"))

    async def send_location(self, chat_id, latitude, longitude, **kwargs):
        self.locations.append((chat_id, latitude, longitude))


@pytest.fixture
async def env(tmp_path):
    settings = Settings(bot_token="x", openai_api_key=None, db_path=str(tmp_path / "t.db"), tz=TZ)
    db = Database(settings.db_path)
    await db.connect()
    bot = FakeBot()
    ai = AIService(settings)
    svc = ReminderService(bot, db, ai, settings)  # type: ignore[arg-type]
    fam = await db.create_family("Семья Тест")
    child = await db.upsert_user(1, "Иван Петров", "child", fam["id"])
    child2 = await db.upsert_user(3, "Ольга Петрова", "child", fam["id"])
    parent = await db.upsert_user(2, "Мария Петрова", "parent", fam["id"])
    yield {"db": db, "bot": bot, "svc": svc, "ai": ai, "fam": fam, "child": child, "child2": child2, "parent": parent}
    svc.shutdown()
    await db.close()


# ---------------------------------------------------------- 1. фото-рецепты
def test_photo_parse_normalization_keeps_check_flags():
    res = normalize_medications({
        "medications": [{"name": "Индапамид", "dosage": "2,5 мг", "times": ["8:00"], "instructions": "утром",
                         "duration": "1 мес", "needs_check": True, "note": "дозировка неразборчива"}],
        "source_notes": "Нижняя строка размыта",
    })
    m = res["medications"][0]
    assert m["times"] == ["08:00"] and m["needs_check"] and m["note"] == "дозировка неразборчива"
    assert res["source_notes"] == "Нижняя строка размыта"


async def test_photo_without_key_is_explained(env):
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        await env["ai"].parse_prescription(images=[b"jpg"])


# ------------------------------------------------- 5. тон и показатели
def test_extract_vitals():
    v = extract_vitals("Давление 150 на 90, пульс 88, сахар 6,4, температура 37,2")
    assert (v["systolic"], v["diastolic"], v["pulse"], v["sugar"], v["temperature"]) == (150, 90, 88, 6.4, 37.2)
    assert extract_vitals("приду в 10-12")["systolic"] is None
    assert extract_vitals("давление 80 на 120")["systolic"] is None  # верхнее меньше нижнего — мусор


def test_heuristic_tone():
    assert heuristic_tone("Внучок, погода плохая, голова болит, сил нет") == ("tired", ["головная боль"])
    assert heuristic_tone("Всё отлично, гуляла в парке")[0] == "cheerful"
    assert heuristic_tone("Мне страшно, не знаю что делать")[0] == "anxious"


async def test_checkin_without_ai_still_has_tone_and_vitals(env):
    a = await env["ai"].analyze_checkin("Что-то устала, голова болит, давление 145/95")
    assert a["tone"] == "tired" and "головная боль" in a["symptoms"] and a["vitals"]["systolic"] == 145


async def test_tone_insight_compares_with_baseline(env):
    db, svc, fam, parent = env["db"], env["svc"], env["fam"], env["parent"]
    now = svc.now()
    for d in range(1, 6):  # обычная неделя — спокойно
        await db.add_checkin(fam["id"], parent["id"], "всё хорошо", "", now - timedelta(days=d), tone="calm")
    await db.add_checkin(fam["id"], parent["id"], "устала, голова болит", "", now,
                         tone="tired", symptoms=["головная боль"])
    note, base = await svc.tone_insight(fam["id"], now.date())
    assert "усталости" in note and "головная боль" in note
    assert "спокойный (5)" in base
    report = await svc.build_report(fam["id"])
    assert "Эмоциональный тон" in report


# --------------------------------------------------------- 2. кнопка жизни
async def test_sos_flow(env):
    db, svc, bot, parent = env["db"], env["svc"], env["bot"], env["parent"]
    sos_id, sent = await svc.trigger_sos(parent)
    assert sent == 2  # двое детей, группы нет
    texts = [t for _, t in bot.sent]
    assert any("СРОЧНО" in t for t in texts) and any("Памятка для звонка" in t for t in texts)
    assert (await db.open_sos(parent["id"]))["id"] == sos_id
    await db.set_sos_location(sos_id, 55.75, 37.62)
    await svc.send_location_to_children(env["fam"]["id"], 55.75, 37.62)
    assert {c for c, _, _ in bot.locations} == {1, 3}
    assert await db.answer_sos(sos_id, env["child"]["id"])
    assert not await db.answer_sos(sos_id, env["child2"]["id"])  # второй не перехватит
    assert await db.resolve_sos(sos_id, svc.now())
    assert await db.open_sos(parent["id"]) is None


# ---------------------------------------------------- 4. групповой режим
async def test_group_routing(env):
    db, svc, bot, fam = env["db"], env["svc"], env["bot"], env["fam"]
    await db.set_group(fam["id"], -100500)
    await svc.notify_children(fam["id"], "сводка")
    assert bot.sent == [(-100500, "сводка")]  # обычное — только в группу
    bot.sent.clear()
    await svc.notify_children(fam["id"], "алерт", urgent=True)
    assert {c for c, _ in bot.sent} == {-100500, 1, 3}  # экстренное — и в личку
    assert (await db.get_family_by_group(-100500))["id"] == fam["id"]


def test_normalize_actions_rejects_unknown_ids():
    acts = normalize_actions([
        {"type": "skip_dose", "medication_id": 1, "date": "2026-11-29", "time": "9:00"},
        {"type": "skip_dose", "medication_id": 99, "date": "2026-11-29", "time": "09:00"},
        {"type": "set_times", "medication_id": "1", "times": ["10:00", "bad"]},
        {"type": "add_event", "title": "Кардиолог", "datetime": "2026-11-29 14:00"},
        {"type": "add_event", "title": "x", "datetime": "завтра"},
        {"type": "drop_database"},
    ], {1})
    assert [a["type"] for a in acts] == ["skip_dose", "set_times", "add_event"]
    assert acts[0]["time"] == "09:00" and acts[1]["times"] == ["10:00"]


async def test_apply_changes_skip_event_and_times(env):
    db, svc, bot, fam = env["db"], env["svc"], env["bot"], env["fam"]
    svc.scheduler.start(paused=True)
    diuretic = await db.add_medication(fam["id"], "Индапамид", "2,5мг", ["08:00"])
    aspirin = await db.add_medication(fam["id"], "Аспирин", "100мг", ["09:00"])
    tomorrow = (svc.now() + timedelta(days=1)).date()
    done = await apply_actions(db, svc, fam["id"], [
        {"type": "skip_dose", "medication_id": diuretic, "date": tomorrow.isoformat(), "time": "08:00"},
        {"type": "set_times", "medication_id": aspirin, "times": ["10:00"]},
        {"type": "add_event", "title": "Кардиолог", "datetime": f"{tomorrow.isoformat()} 14:00"},
    ])
    assert len(done) == 3
    jobs = {j.id for j in svc.scheduler.get_jobs()}
    assert f"med:{aspirin}:10:00" in jobs and f"med:{aspirin}:09:00" not in jobs
    assert any(j.startswith("event:") for j in jobs)

    # разовая отмена: напоминание завтра в 08:00 не уйдёт
    t0 = svc.now().replace(hour=8, minute=0, second=0) + timedelta(days=1)
    assert await db.is_skipped(diuretic, t0)
    svc.now = lambda: t0  # type: ignore[method-assign]
    bot.sent.clear()
    await svc.fire_reminder(diuretic, "08:00")
    assert bot.sent == [] and not await db.log_exists(diuretic, t0)
    assert "отменено семьёй" in await svc.status_text(fam["id"])

    ev = (await db.events_between(fam["id"], tomorrow, tomorrow))[0]
    await svc.event_reminder(ev["id"])
    assert any(c == 2 and "Кардиолог" in t for c, t in bot.sent)
    n = len(bot.sent)
    await svc.event_reminder(ev["id"])  # повторно не напоминает
    assert len(bot.sent) == n


async def test_pending_change_is_single_use(env):
    db = env["db"]
    cid = await db.add_pending_change(env["fam"]["id"], env["child"]["id"], {"actions": []}, env["svc"].now())
    assert (await db.pop_pending_change(cid))["payload"] == {"actions": []}
    assert await db.pop_pending_change(cid) is None


# ------------------------------------------------------- 3. PDF для врача
async def test_doctor_pdf(env):
    db, svc, fam, parent = env["db"], env["svc"], env["fam"], env["parent"]
    med = await db.add_medication(fam["id"], "Эналаприл", "10мг", ["09:00", "21:00"], "после еды")
    now = svc.now()
    for d in range(7):
        day = now - timedelta(days=d)
        r1 = await db.create_log(med, day.replace(hour=9, minute=0, second=0))
        await db.mark_taken(r1["id"], day.replace(hour=9, minute=5, second=0))
        r2 = await db.create_log(med, day.replace(hour=21, minute=0, second=0))
        if d % 3 == 0:
            await db.mark_missed(r2["id"])
        else:
            await db.mark_taken(r2["id"], day.replace(hour=21, minute=10, second=0))
        cid = await db.add_checkin(fam["id"], parent["id"], f"давление {140 + d} на {85 + d}, голова болит", "",
                                   day, tone="tired", symptoms=["головная боль"], is_voice=True)
        await db.add_vitals(fam["id"], parent["id"], day, cid, systolic=140 + d, diastolic=85 + d, pulse=70 + d)
    await db.add_sos(fam["id"], parent["id"], now)
    pdf, filename, data = await build_doctor_report(db, env["ai"], fam["id"], 7, now)
    assert pdf.startswith(b"%PDF") and len(pdf) > 5000
    assert filename.endswith(".pdf")
    taken, missed = data.totals()
    assert (taken, missed) == (11, 3)
    assert data.bp_stats()["high"] >= 5
    assert data.adherence()[0]["pct"] == 79


async def test_doctor_pdf_empty_family(env):
    pdf, _, data = await build_doctor_report(env["db"], env["ai"], env["fam"]["id"], 30, env["svc"].now())
    assert pdf.startswith(b"%PDF") and data.totals() == (0, 0)


# ------------------------------------------------------------ миграция
async def test_migration_from_v1_database(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE families (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, invite_code TEXT NOT NULL UNIQUE);
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL UNIQUE,
            full_name TEXT NOT NULL, role TEXT NOT NULL, family_id INTEGER NOT NULL);
        CREATE TABLE daily_checkins (id INTEGER PRIMARY KEY AUTOINCREMENT, family_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, transcript_or_text TEXT NOT NULL, mood_summary TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL);
        INSERT INTO families (name, invite_code) VALUES ('Старая семья', 'OLD123');
        INSERT INTO users (telegram_id, full_name, role, family_id) VALUES (5, 'Анна', 'parent', 1);
        INSERT INTO daily_checkins (family_id, user_id, transcript_or_text, created_at)
            VALUES (1, 1, 'всё хорошо', '2026-11-01 10:00:00');
    """)
    con.commit()
    con.close()
    db = Database(str(path))
    await db.connect()
    fam = await db.get_family_by_code("OLD123")
    assert fam["group_chat_id"] is None
    from datetime import date
    rows = await db.checkins_between(1, date(2026, 11, 1), date(2026, 11, 1))
    assert rows[0]["tone"] == "" and rows[0]["symptoms"] == []
    await db.set_phone(1, "+79990000000")
    assert (await db.get_user(5))["phone"] == "+79990000000"
    await db.close()


# ------------------------------------------------------------ OpenRouter
def test_openrouter_config():
    base = dict(bot_token="x", db_path=":memory:", tz=TZ)
    ai = AIService(Settings(openai_api_key="sk-or-test", openai_base_url="https://openrouter.ai/api/v1", **base))
    assert ai.enabled and ai.text_model == "openai/gpt-4o-mini"
    assert str(ai.client.base_url).startswith("https://openrouter.ai/api/v1")
    assert not ai.voice_enabled  # Whisper/TTS через OpenRouter недоступны
    ai2 = AIService(Settings(openai_api_key="sk-or-test", openai_base_url="https://openrouter.ai/api/v1",
                             audio_api_key="sk-openai", **base))
    assert ai2.voice_enabled and "openai.com" in str(ai2.audio_client.base_url)
    ai3 = AIService(Settings(openai_api_key="sk-openai", **base))  # прямой OpenAI — всё на одном ключе
    assert ai3.voice_enabled and ai3.text_model == "gpt-4o-mini"
