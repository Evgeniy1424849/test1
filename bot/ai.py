"""Интеграция с OpenAI: разбор рецептов, STT, TTS, анализ чек-инов и вечерние отчёты.

Если OPENAI_API_KEY не задан, сервис работает в упрощённом режиме:
текстовые рецепты разбираются эвристикой, голос и фото недоступны.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any

from openai import AsyncOpenAI

from .config import Settings

log = logging.getLogger(__name__)

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

PARSE_SYSTEM = """Ты — ассистент, который переводит назначения врача в структурированный JSON.
Верни строго JSON вида:
{
  "medications": [
    {"name": "Название", "dosage": "100 мг", "times": ["09:00"], "instructions": "после еды"}
  ],
  "compatibility_notes": "Краткие заметки о совместимости новых препаратов между собой и с уже принимаемыми. Пустая строка, если замечаний нет."
}
Правила:
- times — список времени приёма в формате HH:MM (24ч). Утро = 09:00, обед/день = 14:00, вечер = 20:00, на ночь = 22:00.
  "2 раза в день" = ["09:00","21:00"], "3 раза в день" = ["08:00","14:00","20:00"]. Если время не указано — ["09:00"].
- dosage и instructions — строки (пустые, если не указано).
- Не выдумывай препараты, которых нет в тексте или на фото.
- compatibility_notes — на русском, 1-3 предложения, осторожно, без категоричных медицинских рекомендаций.
"""

CHECKIN_SYSTEM = """Ты анализируешь сообщение пожилого человека для его взрослых детей.
Верни строго JSON:
{
  "kind": "checkin" | "doctor_request" | "help",
  "mood_summary": "очень краткая оценка самочувствия (до 10 слов)",
  "details": "суть сообщения одной-двумя фразами; для doctor_request — какой врач и пожелания по времени; показатели (давление, сахар, температура), если названы"
}
kind = "help", если человек сообщает о резком ухудшении, падении, боли в груди и т.п.
kind = "doctor_request", если человек хочет записаться к врачу.
Иначе kind = "checkin".
"""

REPORT_SYSTEM = """Ты пишешь короткий тёплый вечерний отчёт для взрослых детей о дне их пожилого родителя.
Пиши на русском, 3-6 предложений, без markdown-разметки (можно эмодзи).
Опиши: какие лекарства приняты, какие пропущены, самочувствие по сообщениям, на что обратить внимание.
Не ставь диагнозов и не давай медицинских назначений.
"""


def normalize_medications(data: dict[str, Any]) -> dict[str, Any]:
    """Приводит ответ модели к безопасной структуре."""
    meds = []
    for m in data.get("medications") or []:
        if not isinstance(m, dict) or not str(m.get("name", "")).strip():
            continue
        times = [t.strip() for t in (m.get("times") or []) if isinstance(t, str)]
        times = sorted({t.zfill(5) for t in times if TIME_RE.match(t.zfill(5))}) or ["09:00"]
        meds.append(
            {
                "name": str(m["name"]).strip(),
                "dosage": str(m.get("dosage") or "").strip(),
                "times": times,
                "instructions": str(m.get("instructions") or "").strip(),
            }
        )
    return {
        "medications": meds,
        "compatibility_notes": str(data.get("compatibility_notes") or "").strip(),
    }


_WORD_TIMES = [
    (r"утр", "09:00"),
    (r"обед|днём|днем", "14:00"),
    (r"вечер", "20:00"),
    (r"на ночь|перед сном", "22:00"),
]
_DOSAGE_RE = re.compile(r"\d+[.,]?\d*\s*(мг|мкг|мл|г|ед|таб\w*|капс\w*|кап\w*)", re.I)
_INSTR_RE = re.compile(r"(до еды|после еды|во время еды|натощак|запивая[^,;]*)", re.I)
_CLOCK_RE = re.compile(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b")


def fallback_parse(text: str) -> dict[str, Any]:
    """Простой разбор без ИИ: «Аспирин 100мг утром, Омепразол вечером до еды»."""
    meds = []
    for chunk in re.split(r"[,;\n]+", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        low = chunk.lower()
        times = {f"{int(h):02d}:{m}" for h, m in _CLOCK_RE.findall(chunk)}
        for pattern, t in _WORD_TIMES:
            if re.search(pattern, low):
                times.add(t)
        if re.search(r"2 раза|дважды", low):
            times |= {"09:00", "21:00"}
        if re.search(r"3 раза|трижды", low):
            times |= {"08:00", "14:00", "20:00"}
        dosage_m = _DOSAGE_RE.search(chunk)
        instr_m = _INSTR_RE.search(chunk)
        name_part = _CLOCK_RE.sub("", chunk)
        if dosage_m:
            name_part = name_part[: dosage_m.start()]
        name = re.split(r"\s+(утр|вечер|днём|днем|обед|на ночь|перед|до|после|во|по|\d)", name_part, maxsplit=1)[0]
        name = re.sub(r"\s+(в|во|на|по)$", "", name.strip(" .-")).strip()
        if not name:
            continue
        meds.append(
            {
                "name": name[:1].upper() + name[1:],
                "dosage": dosage_m.group(0).replace(" ", "") if dosage_m else "",
                "times": sorted(times) or ["09:00"],
                "instructions": instr_m.group(0) if instr_m else "",
            }
        )
    return {"medications": meds, "compatibility_notes": ""}


class AIService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = AsyncOpenAI(api_key=settings.openai_api_key) if settings.openai_api_key else None

    @property
    def enabled(self) -> bool:
        return self.client is not None

    async def _json(self, system: str, user_content: Any) -> dict[str, Any]:
        assert self.client is not None
        resp = await self.client.chat.completions.create(
            model=self.settings.text_model,
            response_format={"type": "json_object"},
            temperature=0.2,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user_content}],
        )
        return json.loads(resp.choices[0].message.content or "{}")

    async def parse_prescription(
        self,
        text: str | None = None,
        image: bytes | None = None,
        existing: list[str] | None = None,
    ) -> dict[str, Any]:
        existing_txt = ", ".join(existing or []) or "нет"
        if not self.enabled:
            if image is not None:
                raise RuntimeError("Распознавание фото требует OPENAI_API_KEY")
            return fallback_parse(text or "")

        intro = f"Уже принимаемые препараты: {existing_txt}.\n"
        if image is not None:
            b64 = base64.b64encode(image).decode()
            content: Any = [
                {"type": "text", "text": intro + "Разбери назначения с фото рецепта." + (f"\nПодпись: {text}" if text else "")},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ]
        else:
            content = intro + "Назначения:\n" + (text or "")
        return normalize_medications(await self._json(PARSE_SYSTEM, content))

    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        if not self.enabled:
            raise RuntimeError("Распознавание голоса требует OPENAI_API_KEY")
        assert self.client is not None
        resp = await self.client.audio.transcriptions.create(
            model=self.settings.stt_model, file=(filename, audio), language="ru"
        )
        return resp.text.strip()

    async def tts(self, text: str) -> bytes | None:
        """Озвучка в OGG/Opus — формат голосовых сообщений Telegram. None при ошибке."""
        if not self.enabled:
            return None
        assert self.client is not None
        try:
            resp = await self.client.audio.speech.create(
                model=self.settings.tts_model,
                voice=self.settings.tts_voice,
                input=text,
                response_format="opus",
            )
            return resp.content
        except Exception:  # озвучка — бонус, напоминание должно уйти в любом случае
            log.exception("TTS failed")
            return None

    async def analyze_checkin(self, text: str, hint: str | None = None) -> dict[str, str]:
        default_kind = hint or "checkin"
        if not self.enabled:
            return {"kind": default_kind, "mood_summary": "", "details": text}
        try:
            prefix = f"(Человек нажал кнопку «{'Запись к врачу' if hint == 'doctor_request' else 'Как самочувствие'}».)\n" if hint else ""
            data = await self._json(CHECKIN_SYSTEM, prefix + text)
        except Exception:
            log.exception("Check-in analysis failed")
            return {"kind": default_kind, "mood_summary": "", "details": text}
        kind = data.get("kind") if data.get("kind") in {"checkin", "doctor_request", "help"} else default_kind
        return {
            "kind": kind,
            "mood_summary": str(data.get("mood_summary") or "").strip(),
            "details": str(data.get("details") or text).strip(),
        }

    async def evening_report(self, parent_names: str, logs_text: str, checkins_text: str) -> str | None:
        if not self.enabled:
            return None
        assert self.client is not None
        try:
            resp = await self.client.chat.completions.create(
                model=self.settings.text_model,
                temperature=0.5,
                messages=[
                    {"role": "system", "content": REPORT_SYSTEM},
                    {
                        "role": "user",
                        "content": f"Родитель: {parent_names}\n\nПриём лекарств:\n{logs_text}\n\nСообщения о самочувствии:\n{checkins_text}",
                    },
                ],
            )
            return (resp.choices[0].message.content or "").strip() or None
        except Exception:
            log.exception("Evening report generation failed")
            return None
