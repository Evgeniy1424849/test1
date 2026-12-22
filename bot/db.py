"""Асинхронный слой доступа к SQLite (aiosqlite).

Все даты хранятся строками 'YYYY-MM-DD HH:MM:SS' в локальном часовом поясе семьи.
Схема создаётся при старте; новые колонки добавляются мягкой миграцией (_migrate),
поэтому база от предыдущей версии бота продолжает работать.
"""
from __future__ import annotations

import json
import secrets
import string
from datetime import date, datetime, timedelta
from typing import Any

import aiosqlite

DT_FMT = "%Y-%m-%d %H:%M:%S"

SCHEMA = """
CREATE TABLE IF NOT EXISTS families (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    invite_code   TEXT NOT NULL UNIQUE,
    group_chat_id INTEGER UNIQUE
);

CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL UNIQUE,
    full_name   TEXT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('child', 'parent')),
    family_id   INTEGER NOT NULL REFERENCES families(id),
    phone       TEXT
);

CREATE TABLE IF NOT EXISTS medications (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id           INTEGER NOT NULL REFERENCES families(id),
    name                TEXT NOT NULL,
    dosage              TEXT NOT NULL DEFAULT '',
    schedule_times      TEXT NOT NULL DEFAULT '[]',
    instructions        TEXT NOT NULL DEFAULT '',
    compatibility_notes TEXT NOT NULL DEFAULT '',
    active              INTEGER NOT NULL DEFAULT 1,
    parent_id           INTEGER REFERENCES users(id),  -- NULL — для всех родителей семьи
    end_date            TEXT                            -- последний день курса (YYYY-MM-DD) или NULL
);

CREATE TABLE IF NOT EXISTS medication_logs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    medication_id  INTEGER NOT NULL REFERENCES medications(id),
    scheduled_time TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'taken', 'missed')),
    responded_at   TEXT,
    UNIQUE (medication_id, scheduled_time)
);

CREATE TABLE IF NOT EXISTS daily_checkins (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id          INTEGER NOT NULL REFERENCES families(id),
    user_id            INTEGER NOT NULL REFERENCES users(id),
    transcript_or_text TEXT NOT NULL,
    mood_summary       TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    kind               TEXT NOT NULL DEFAULT 'checkin',
    tone               TEXT NOT NULL DEFAULT '',
    tone_note          TEXT NOT NULL DEFAULT '',
    symptoms           TEXT NOT NULL DEFAULT '[]',
    is_voice           INTEGER NOT NULL DEFAULT 0
);

-- Показатели здоровья (давление, пульс, сахар, температура), извлечённые из чек-инов
CREATE TABLE IF NOT EXISTS vitals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id   INTEGER NOT NULL REFERENCES families(id),
    user_id     INTEGER NOT NULL REFERENCES users(id),
    checkin_id  INTEGER REFERENCES daily_checkins(id),
    measured_at TEXT NOT NULL,
    systolic    INTEGER,
    diastolic   INTEGER,
    pulse       INTEGER,
    sugar       REAL,
    temperature REAL
);

-- Разовая отмена приёма («завтра отмени утренний приём мочегонного»)
CREATE TABLE IF NOT EXISTS dose_skips (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    medication_id  INTEGER NOT NULL REFERENCES medications(id),
    scheduled_time TEXT NOT NULL,
    reason         TEXT NOT NULL DEFAULT '',
    UNIQUE (medication_id, scheduled_time)
);

-- События семьи (визит к врачу и т.п.) с напоминанием
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id  INTEGER NOT NULL REFERENCES families(id),
    title      TEXT NOT NULL,
    event_time TEXT NOT NULL,
    reminded   INTEGER NOT NULL DEFAULT 0
);

-- Изменения расписания, ожидающие подтверждения координатором
CREATE TABLE IF NOT EXISTS pending_changes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id  INTEGER NOT NULL REFERENCES families(id),
    payload    TEXT NOT NULL,
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);

-- Экстренные вызовы «Кнопки жизни»
CREATE TABLE IF NOT EXISTS sos_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id   INTEGER NOT NULL REFERENCES families(id),
    user_id     INTEGER NOT NULL REFERENCES users(id),
    created_at  TEXT NOT NULL,
    latitude    REAL,
    longitude   REAL,
    answered_by INTEGER REFERENCES users(id),
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_logs_status ON medication_logs(status);
CREATE INDEX IF NOT EXISTS idx_checkins_family ON daily_checkins(family_id, created_at);
CREATE INDEX IF NOT EXISTS idx_vitals_family ON vitals(family_id, measured_at);
"""

# Колонки, появившиеся после первой версии (таблица, колонка, DDL)
MIGRATIONS = [
    ("families", "group_chat_id", "INTEGER"),
    ("users", "phone", "TEXT"),
    ("daily_checkins", "kind", "TEXT NOT NULL DEFAULT 'checkin'"),
    ("daily_checkins", "tone", "TEXT NOT NULL DEFAULT ''"),
    ("daily_checkins", "tone_note", "TEXT NOT NULL DEFAULT ''"),
    ("daily_checkins", "symptoms", "TEXT NOT NULL DEFAULT '[]'"),
    ("daily_checkins", "is_voice", "INTEGER NOT NULL DEFAULT 0"),
    ("medications", "parent_id", "INTEGER REFERENCES users(id)"),
    ("medications", "end_date", "TEXT"),
]


def fmt_dt(dt: datetime) -> str:
    return dt.replace(tzinfo=None, microsecond=0).strftime(DT_FMT)


def parse_dt(value: str) -> datetime:
    return datetime.strptime(value, DT_FMT)


def _day_bounds(day: date) -> tuple[str, str]:
    return f"{day.isoformat()} 00:00:00", f"{day.isoformat()} 23:59:59"


def _range_bounds(start: date, end: date) -> tuple[str, str]:
    return f"{start.isoformat()} 00:00:00", f"{end.isoformat()} 23:59:59"


def _med(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if "schedule_times" in d:
        d["schedule_times"] = json.loads(d["schedule_times"] or "[]")
    return d


def _checkin(d: dict[str, Any]) -> dict[str, Any]:
    d["symptoms"] = json.loads(d.get("symptoms") or "[]")
    return d


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._migrate()
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def _migrate(self) -> None:
        """Добавляет недостающие колонки в таблицы, созданные прошлой версией."""
        for table, column, ddl in MIGRATIONS:
            async with self.conn.execute(f"PRAGMA table_info({table})") as cur:
                cols = {r["name"] for r in await cur.fetchall()}
            if cols and column not in cols:
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        await self.conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        async with self.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def _all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def _exec(self, sql: str, params: tuple = ()) -> aiosqlite.Cursor:
        cur = await self.conn.execute(sql, params)
        await self.conn.commit()
        return cur

    # ---------- families ----------
    async def create_family(self, name: str) -> dict[str, Any]:
        alphabet = string.ascii_uppercase + string.digits
        for _ in range(20):
            code = "".join(secrets.choice(alphabet) for _ in range(6))
            try:
                cur = await self._exec(
                    "INSERT INTO families (name, invite_code) VALUES (?, ?)", (name, code)
                )
                return {"id": cur.lastrowid, "name": name, "invite_code": code, "group_chat_id": None}
            except aiosqlite.IntegrityError:
                continue
        raise RuntimeError("Не удалось сгенерировать уникальный инвайт-код")

    async def get_family(self, family_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM families WHERE id = ?", (family_id,))

    async def get_family_by_code(self, code: str) -> dict[str, Any] | None:
        return await self._one(
            "SELECT * FROM families WHERE invite_code = ?", (code.strip().upper(),)
        )

    async def get_family_by_group(self, chat_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM families WHERE group_chat_id = ?", (chat_id,))

    async def set_group(self, family_id: int, chat_id: int | None) -> None:
        if chat_id is not None:  # одна группа — одна семья
            await self.conn.execute(
                "UPDATE families SET group_chat_id = NULL WHERE group_chat_id = ?", (chat_id,)
            )
        await self._exec("UPDATE families SET group_chat_id = ? WHERE id = ?", (chat_id, family_id))

    async def all_families(self) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM families")

    # ---------- users ----------
    async def get_user(self, telegram_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))

    async def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM users WHERE id = ?", (user_id,))

    async def upsert_user(
        self, telegram_id: int, full_name: str, role: str, family_id: int
    ) -> dict[str, Any]:
        await self._exec(
            """INSERT INTO users (telegram_id, full_name, role, family_id) VALUES (?, ?, ?, ?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 full_name = excluded.full_name, role = excluded.role, family_id = excluded.family_id""",
            (telegram_id, full_name, role, family_id),
        )
        user = await self.get_user(telegram_id)
        assert user is not None
        return user

    async def set_phone(self, user_id: int, phone: str) -> None:
        await self._exec("UPDATE users SET phone = ? WHERE id = ?", (phone, user_id))

    async def family_members(self, family_id: int, role: str | None = None) -> list[dict[str, Any]]:
        if role:
            return await self._all(
                "SELECT * FROM users WHERE family_id = ? AND role = ? ORDER BY id", (family_id, role)
            )
        return await self._all("SELECT * FROM users WHERE family_id = ? ORDER BY id", (family_id,))

    # ---------- medications ----------
    async def add_medication(
        self,
        family_id: int,
        name: str,
        dosage: str,
        schedule_times: list[str],
        instructions: str = "",
        compatibility_notes: str = "",
        parent_id: int | None = None,
        end_date: date | None = None,
    ) -> int:
        cur = await self._exec(
            """INSERT INTO medications
               (family_id, name, dosage, schedule_times, instructions, compatibility_notes, parent_id, end_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (family_id, name, dosage, json.dumps(schedule_times), instructions, compatibility_notes,
             parent_id, end_date.isoformat() if end_date else None),
        )
        return int(cur.lastrowid)

    async def update_medication(self, med_id: int, **fields: Any) -> None:
        allowed = {"name", "dosage", "schedule_times", "instructions"}
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Нельзя изменить поле {k}")
            sets.append(f"{k} = ?")
            params.append(json.dumps(v) if k == "schedule_times" else v)
        if sets:
            await self._exec(f"UPDATE medications SET {', '.join(sets)} WHERE id = ?", (*params, med_id))

    async def get_medication(self, med_id: int) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM medications WHERE id = ?", (med_id,)) as cur:
            return _med(await cur.fetchone())

    async def list_medications(self, family_id: int, parent_id: int | None = None) -> list[dict[str, Any]]:
        """Активные лекарства семьи; с parent_id — только этого родителя и общие (parent_id IS NULL)."""
        sql = "SELECT * FROM medications WHERE family_id = ? AND active = 1"
        params: tuple = (family_id,)
        if parent_id is not None:
            sql += " AND (parent_id IS NULL OR parent_id = ?)"
            params += (parent_id,)
        async with self.conn.execute(sql + " ORDER BY id", params) as cur:
            return [_med(r) for r in await cur.fetchall()]  # type: ignore[misc]

    async def finished_courses(self, today: date) -> list[dict[str, Any]]:
        """Активные лекарства, у которых курс закончился до сегодняшнего дня."""
        async with self.conn.execute(
            "SELECT * FROM medications WHERE active = 1 AND end_date IS NOT NULL AND end_date < ?",
            (today.isoformat(),),
        ) as cur:
            return [_med(r) for r in await cur.fetchall()]  # type: ignore[misc]

    async def all_active_medications(self) -> list[dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM medications WHERE active = 1") as cur:
            return [_med(r) for r in await cur.fetchall()]  # type: ignore[misc]

    async def deactivate_medication(self, med_id: int) -> None:
        await self.conn.execute("UPDATE medications SET active = 0 WHERE id = ?", (med_id,))
        # Незакрытые ожидания по удалённому лекарству больше не актуальны.
        await self._exec(
            "DELETE FROM medication_logs WHERE medication_id = ? AND status = 'pending'", (med_id,)
        )

    # ---------- dose skips ----------
    async def add_skip(self, medication_id: int, scheduled: datetime, reason: str = "") -> None:
        await self._exec(
            "INSERT OR IGNORE INTO dose_skips (medication_id, scheduled_time, reason) VALUES (?, ?, ?)",
            (medication_id, fmt_dt(scheduled), reason),
        )

    async def is_skipped(self, medication_id: int, scheduled: datetime) -> bool:
        row = await self._one(
            "SELECT 1 AS x FROM dose_skips WHERE medication_id = ? AND scheduled_time = ?",
            (medication_id, fmt_dt(scheduled)),
        )
        return row is not None

    async def skips_for_day(self, family_id: int, day: date) -> list[dict[str, Any]]:
        start, end = _day_bounds(day)
        return await self._all(
            """SELECT s.* FROM dose_skips s JOIN medications m ON m.id = s.medication_id
               WHERE m.family_id = ? AND s.scheduled_time BETWEEN ? AND ?""",
            (family_id, start, end),
        )

    # ---------- medication logs ----------
    async def create_log(self, medication_id: int, scheduled: datetime) -> dict[str, Any]:
        """Создаёт лог приёма (идемпотентно для пары лекарство+время)."""
        ts = fmt_dt(scheduled)
        await self._exec(
            "INSERT OR IGNORE INTO medication_logs (medication_id, scheduled_time) VALUES (?, ?)",
            (medication_id, ts),
        )
        row = await self._one(
            "SELECT * FROM medication_logs WHERE medication_id = ? AND scheduled_time = ?",
            (medication_id, ts),
        )
        assert row is not None
        return row

    async def log_exists(self, medication_id: int, scheduled: datetime) -> bool:
        row = await self._one(
            "SELECT 1 AS x FROM medication_logs WHERE medication_id = ? AND scheduled_time = ?",
            (medication_id, fmt_dt(scheduled)),
        )
        return row is not None

    async def get_log(self, log_id: int) -> dict[str, Any] | None:
        return await self._one(
            """SELECT l.*, m.name AS med_name, m.dosage, m.instructions, m.family_id, m.parent_id
               FROM medication_logs l JOIN medications m ON m.id = l.medication_id
               WHERE l.id = ?""",
            (log_id,),
        )

    async def mark_taken(self, log_id: int, at: datetime) -> bool:
        """Отмечает приём. Разрешено и из 'missed' — родитель мог выпить позже."""
        cur = await self._exec(
            """UPDATE medication_logs SET status = 'taken', responded_at = ?
               WHERE id = ? AND status IN ('pending', 'missed')""",
            (fmt_dt(at), log_id),
        )
        return cur.rowcount > 0

    async def mark_missed(self, log_id: int) -> bool:
        cur = await self._exec(
            "UPDATE medication_logs SET status = 'missed' WHERE id = ? AND status = 'pending'",
            (log_id,),
        )
        return cur.rowcount > 0

    async def pending_logs(self) -> list[dict[str, Any]]:
        return await self._all(
            """SELECT l.* FROM medication_logs l JOIN medications m ON m.id = l.medication_id
               WHERE l.status = 'pending' AND m.active = 1"""
        )

    async def logs_between(self, family_id: int, start: date, end: date) -> list[dict[str, Any]]:
        lo, hi = _range_bounds(start, end)
        return await self._all(
            """SELECT l.*, m.name AS med_name, m.dosage, m.parent_id
               FROM medication_logs l JOIN medications m ON m.id = l.medication_id
               WHERE m.family_id = ? AND l.scheduled_time BETWEEN ? AND ?
               ORDER BY l.scheduled_time""",
            (family_id, lo, hi),
        )

    async def logs_for_day(self, family_id: int, day: date) -> list[dict[str, Any]]:
        return await self.logs_between(family_id, day, day)

    # ---------- check-ins ----------
    async def add_checkin(
        self,
        family_id: int,
        user_id: int,
        text: str,
        mood_summary: str,
        at: datetime,
        *,
        kind: str = "checkin",
        tone: str = "",
        tone_note: str = "",
        symptoms: list[str] | None = None,
        is_voice: bool = False,
    ) -> int:
        cur = await self._exec(
            """INSERT INTO daily_checkins
               (family_id, user_id, transcript_or_text, mood_summary, created_at,
                kind, tone, tone_note, symptoms, is_voice)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (family_id, user_id, text, mood_summary, fmt_dt(at), kind, tone, tone_note,
             json.dumps(symptoms or [], ensure_ascii=False), int(is_voice)),
        )
        return int(cur.lastrowid)

    async def checkins_between(self, family_id: int, start: date, end: date) -> list[dict[str, Any]]:
        lo, hi = _range_bounds(start, end)
        rows = await self._all(
            """SELECT c.*, u.full_name FROM daily_checkins c JOIN users u ON u.id = c.user_id
               WHERE c.family_id = ? AND c.created_at BETWEEN ? AND ? ORDER BY c.created_at""",
            (family_id, lo, hi),
        )
        return [_checkin(r) for r in rows]

    async def checkins_for_day(self, family_id: int, day: date) -> list[dict[str, Any]]:
        return await self.checkins_between(family_id, day, day)

    async def tone_baseline(self, family_id: int, day: date, days: int = 7) -> dict[str, int]:
        """Частота эмоциональных тонов за `days` дней ДО `day` — «обычное» состояние."""
        rows = await self.checkins_between(family_id, day - timedelta(days=days), day - timedelta(days=1))
        counts: dict[str, int] = {}
        for r in rows:
            if r["tone"]:
                counts[r["tone"]] = counts.get(r["tone"], 0) + 1
        return counts

    # ---------- vitals ----------
    async def add_vitals(
        self, family_id: int, user_id: int, at: datetime, checkin_id: int | None = None, **values: Any
    ) -> int | None:
        keys = ["systolic", "diastolic", "pulse", "sugar", "temperature"]
        vals = [values.get(k) for k in keys]
        if all(v is None for v in vals):
            return None
        cur = await self._exec(
            f"""INSERT INTO vitals (family_id, user_id, checkin_id, measured_at, {', '.join(keys)})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (family_id, user_id, checkin_id, fmt_dt(at), *vals),
        )
        return int(cur.lastrowid)

    async def vitals_between(self, family_id: int, start: date, end: date) -> list[dict[str, Any]]:
        lo, hi = _range_bounds(start, end)
        return await self._all(
            "SELECT * FROM vitals WHERE family_id = ? AND measured_at BETWEEN ? AND ? ORDER BY measured_at",
            (family_id, lo, hi),
        )

    # ---------- events ----------
    async def add_event(self, family_id: int, title: str, at: datetime) -> int:
        cur = await self._exec(
            "INSERT INTO events (family_id, title, event_time) VALUES (?, ?, ?)",
            (family_id, title, fmt_dt(at)),
        )
        return int(cur.lastrowid)

    async def get_event(self, event_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM events WHERE id = ?", (event_id,))

    async def upcoming_events(self, after: datetime) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT * FROM events WHERE event_time > ? AND reminded = 0 ORDER BY event_time", (fmt_dt(after),)
        )

    async def events_between(self, family_id: int, start: date, end: date) -> list[dict[str, Any]]:
        lo, hi = _range_bounds(start, end)
        return await self._all(
            "SELECT * FROM events WHERE family_id = ? AND event_time BETWEEN ? AND ? ORDER BY event_time",
            (family_id, lo, hi),
        )

    async def mark_event_reminded(self, event_id: int) -> bool:
        cur = await self._exec("UPDATE events SET reminded = 1 WHERE id = ? AND reminded = 0", (event_id,))
        return cur.rowcount > 0

    # ---------- pending changes ----------
    async def add_pending_change(self, family_id: int, user_id: int, payload: dict, at: datetime) -> int:
        cur = await self._exec(
            "INSERT INTO pending_changes (family_id, payload, created_by, created_at) VALUES (?, ?, ?, ?)",
            (family_id, json.dumps(payload, ensure_ascii=False), user_id, fmt_dt(at)),
        )
        return int(cur.lastrowid)

    async def pop_pending_change(self, change_id: int) -> dict[str, Any] | None:
        """Достаёт и удаляет изменение — повторное нажатие «Применить» ничего не сделает."""
        row = await self._one("SELECT * FROM pending_changes WHERE id = ?", (change_id,))
        if row:
            cur = await self._exec("DELETE FROM pending_changes WHERE id = ?", (change_id,))
            if cur.rowcount == 0:
                return None
            row["payload"] = json.loads(row["payload"])
        return row

    async def get_pending_change(self, change_id: int) -> dict[str, Any] | None:
        row = await self._one("SELECT * FROM pending_changes WHERE id = ?", (change_id,))
        if row:
            row["payload"] = json.loads(row["payload"])
        return row

    # ---------- SOS ----------
    async def add_sos(self, family_id: int, user_id: int, at: datetime) -> int:
        cur = await self._exec(
            "INSERT INTO sos_events (family_id, user_id, created_at) VALUES (?, ?, ?)",
            (family_id, user_id, fmt_dt(at)),
        )
        return int(cur.lastrowid)

    async def get_sos(self, sos_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM sos_events WHERE id = ?", (sos_id,))

    async def open_sos(self, user_id: int) -> dict[str, Any] | None:
        return await self._one(
            "SELECT * FROM sos_events WHERE user_id = ? AND resolved_at IS NULL ORDER BY id DESC LIMIT 1",
            (user_id,),
        )

    async def set_sos_location(self, sos_id: int, lat: float, lon: float) -> None:
        await self._exec("UPDATE sos_events SET latitude = ?, longitude = ? WHERE id = ?", (lat, lon, sos_id))

    async def answer_sos(self, sos_id: int, user_id: int) -> bool:
        cur = await self._exec(
            "UPDATE sos_events SET answered_by = ? WHERE id = ? AND answered_by IS NULL", (user_id, sos_id)
        )
        return cur.rowcount > 0

    async def resolve_sos(self, sos_id: int, at: datetime) -> bool:
        cur = await self._exec(
            "UPDATE sos_events SET resolved_at = ? WHERE id = ? AND resolved_at IS NULL", (fmt_dt(at), sos_id)
        )
        return cur.rowcount > 0

    async def sos_between(self, family_id: int, start: date, end: date) -> list[dict[str, Any]]:
        lo, hi = _range_bounds(start, end)
        return await self._all(
            "SELECT * FROM sos_events WHERE family_id = ? AND created_at BETWEEN ? AND ? ORDER BY created_at",
            (family_id, lo, hi),
        )
