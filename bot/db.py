"""Асинхронный слой доступа к SQLite (aiosqlite).

Все даты хранятся строками 'YYYY-MM-DD HH:MM:SS' в локальном часовом поясе семьи.
"""
from __future__ import annotations

import json
import secrets
import string
from datetime import date, datetime
from typing import Any

import aiosqlite

DT_FMT = "%Y-%m-%d %H:%M:%S"

SCHEMA = """
CREATE TABLE IF NOT EXISTS families (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    invite_code TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL UNIQUE,
    full_name   TEXT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('child', 'parent')),
    family_id   INTEGER NOT NULL REFERENCES families(id)
);

CREATE TABLE IF NOT EXISTS medications (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id           INTEGER NOT NULL REFERENCES families(id),
    name                TEXT NOT NULL,
    dosage              TEXT NOT NULL DEFAULT '',
    schedule_times      TEXT NOT NULL DEFAULT '[]',
    instructions        TEXT NOT NULL DEFAULT '',
    compatibility_notes TEXT NOT NULL DEFAULT '',
    active              INTEGER NOT NULL DEFAULT 1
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
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_logs_status ON medication_logs(status);
CREATE INDEX IF NOT EXISTS idx_checkins_family ON daily_checkins(family_id, created_at);
"""


def fmt_dt(dt: datetime) -> str:
    return dt.replace(tzinfo=None, microsecond=0).strftime(DT_FMT)


def parse_dt(value: str) -> datetime:
    return datetime.strptime(value, DT_FMT)


def _day_bounds(day: date) -> tuple[str, str]:
    return f"{day.isoformat()} 00:00:00", f"{day.isoformat()} 23:59:59"


def _med(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if "schedule_times" in d:
        d["schedule_times"] = json.loads(d["schedule_times"] or "[]")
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
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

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

    # ---------- families ----------
    async def create_family(self, name: str) -> dict[str, Any]:
        alphabet = string.ascii_uppercase + string.digits
        for _ in range(20):
            code = "".join(secrets.choice(alphabet) for _ in range(6))
            try:
                cur = await self.conn.execute(
                    "INSERT INTO families (name, invite_code) VALUES (?, ?)", (name, code)
                )
                await self.conn.commit()
                return {"id": cur.lastrowid, "name": name, "invite_code": code}
            except aiosqlite.IntegrityError:
                continue
        raise RuntimeError("Не удалось сгенерировать уникальный инвайт-код")

    async def get_family(self, family_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM families WHERE id = ?", (family_id,))

    async def get_family_by_code(self, code: str) -> dict[str, Any] | None:
        return await self._one(
            "SELECT * FROM families WHERE invite_code = ?", (code.strip().upper(),)
        )

    async def all_families(self) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM families")

    # ---------- users ----------
    async def get_user(self, telegram_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))

    async def upsert_user(
        self, telegram_id: int, full_name: str, role: str, family_id: int
    ) -> dict[str, Any]:
        await self.conn.execute(
            """INSERT INTO users (telegram_id, full_name, role, family_id) VALUES (?, ?, ?, ?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 full_name = excluded.full_name, role = excluded.role, family_id = excluded.family_id""",
            (telegram_id, full_name, role, family_id),
        )
        await self.conn.commit()
        user = await self.get_user(telegram_id)
        assert user is not None
        return user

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
    ) -> int:
        cur = await self.conn.execute(
            """INSERT INTO medications
               (family_id, name, dosage, schedule_times, instructions, compatibility_notes)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (family_id, name, dosage, json.dumps(schedule_times), instructions, compatibility_notes),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def get_medication(self, med_id: int) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM medications WHERE id = ?", (med_id,)) as cur:
            return _med(await cur.fetchone())

    async def list_medications(self, family_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM medications WHERE family_id = ? AND active = 1 ORDER BY id", (family_id,)
        ) as cur:
            return [_med(r) for r in await cur.fetchall()]  # type: ignore[misc]

    async def all_active_medications(self) -> list[dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM medications WHERE active = 1") as cur:
            return [_med(r) for r in await cur.fetchall()]  # type: ignore[misc]

    async def deactivate_medication(self, med_id: int) -> None:
        await self.conn.execute("UPDATE medications SET active = 0 WHERE id = ?", (med_id,))
        # Незакрытые ожидания по удалённому лекарству больше не актуальны.
        await self.conn.execute(
            "DELETE FROM medication_logs WHERE medication_id = ? AND status = 'pending'", (med_id,)
        )
        await self.conn.commit()

    # ---------- medication logs ----------
    async def create_log(self, medication_id: int, scheduled: datetime) -> dict[str, Any]:
        """Создаёт лог приёма (идемпотентно для пары лекарство+время)."""
        ts = fmt_dt(scheduled)
        await self.conn.execute(
            "INSERT OR IGNORE INTO medication_logs (medication_id, scheduled_time) VALUES (?, ?)",
            (medication_id, ts),
        )
        await self.conn.commit()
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
            """SELECT l.*, m.name AS med_name, m.dosage, m.instructions, m.family_id
               FROM medication_logs l JOIN medications m ON m.id = l.medication_id
               WHERE l.id = ?""",
            (log_id,),
        )

    async def mark_taken(self, log_id: int, at: datetime) -> bool:
        """Отмечает приём. Разрешено и из 'missed' — родитель мог выпить позже."""
        cur = await self.conn.execute(
            """UPDATE medication_logs SET status = 'taken', responded_at = ?
               WHERE id = ? AND status IN ('pending', 'missed')""",
            (fmt_dt(at), log_id),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def mark_missed(self, log_id: int) -> bool:
        cur = await self.conn.execute(
            "UPDATE medication_logs SET status = 'missed' WHERE id = ? AND status = 'pending'",
            (log_id,),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def pending_logs(self) -> list[dict[str, Any]]:
        return await self._all(
            """SELECT l.* FROM medication_logs l JOIN medications m ON m.id = l.medication_id
               WHERE l.status = 'pending' AND m.active = 1"""
        )

    async def logs_for_day(self, family_id: int, day: date) -> list[dict[str, Any]]:
        start, end = _day_bounds(day)
        return await self._all(
            """SELECT l.*, m.name AS med_name, m.dosage
               FROM medication_logs l JOIN medications m ON m.id = l.medication_id
               WHERE m.family_id = ? AND l.scheduled_time BETWEEN ? AND ?
               ORDER BY l.scheduled_time""",
            (family_id, start, end),
        )

    # ---------- check-ins ----------
    async def add_checkin(
        self, family_id: int, user_id: int, text: str, mood_summary: str, at: datetime
    ) -> int:
        cur = await self.conn.execute(
            """INSERT INTO daily_checkins
               (family_id, user_id, transcript_or_text, mood_summary, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (family_id, user_id, text, mood_summary, fmt_dt(at)),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def checkins_for_day(self, family_id: int, day: date) -> list[dict[str, Any]]:
        start, end = _day_bounds(day)
        return await self._all(
            """SELECT c.*, u.full_name FROM daily_checkins c JOIN users u ON u.id = c.user_id
               WHERE c.family_id = ? AND c.created_at BETWEEN ? AND ? ORDER BY c.created_at""",
            (family_id, start, end),
        )
