"""Интеграция с OpenAI: разбор рецептов (текст и фото), STT, TTS, анализ чек-инов
с эмоциональным тоном, команды семьи для изменения расписания, сценарий звонка при SOS,
вечерние отчёты и резюме для врача.

Если OPENAI_API_KEY не задан, сервис работает в упрощённом режиме: текстовые рецепты
и показатели (давление, пульс…) разбираются эвристикой, голос/фото/команды недоступны.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from datetime import datetime
from typing import Any

from openai import AsyncOpenAI

from .config import Settings

log = logging.getLogger(__name__)

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Эмоциональные тоны: код -> (подпись, эмодзи)
TONES: dict[str, tuple[str, str]] = {
    "cheerful": ("бодрый", "😊"),
    "calm": ("спокойный", "🙂"),
    "tired": ("уставший", "😮‍💨"),
    "anxious": ("тревожный", "😟"),
    "sad": ("грустный", "😔"),
    "irritated": ("раздражённый", "😤"),
    "confused": ("растерянный", "😕"),
}
NEGATIVE_TONES = {"tired", "anxious", "sad", "irritated", "confused"}

PARSE_SYSTEM = """Ты — ассистент, который переводит назначения врача в структурированный JSON.
Источник может быть текстом или фото рецепта/выписки (часто рукописного, с сокращениями:
"т." = таблетка, "р/д" = раз в день, "утр." = утром, "н/н" = на ночь, "до ед." = до еды, "№30" = количество).
Верни строго JSON вида:
{
  "medications": [
    {"name": "Название", "dosage": "100 мг", "times": ["09:00"], "instructions": "после еды",
     "duration": "14 дней", "needs_check": false, "note": ""}
  ],
  "compatibility_notes": "Краткие заметки о совместимости новых препаратов между собой и с уже принимаемыми. Пустая строка, если замечаний нет.",
  "source_notes": "Что не удалось прочитать или требует уточнения. Пустая строка, если всё ясно."
}
Правила:
- times — список времени приёма в формате HH:MM (24ч). Утро = 09:00, обед/день = 14:00, вечер = 20:00, на ночь = 22:00.
  "2 раза в день" = ["09:00","21:00"], "3 раза в день" = ["08:00","14:00","20:00"]. Если время не указано — ["09:00"].
- dosage, instructions, duration — строки (пустые, если не указано).
- needs_check = true, если название или дозировку пришлось угадывать по неразборчивому почерку; в note — что именно проверить.
- Не выдумывай препараты, которых нет в тексте или на фото. Игнорируй ФИО, печати, адреса клиники.
- Если на фото нет назначений лекарств, верни "medications": [] и опиши причину в source_notes.
- compatibility_notes — на русском, 1-3 предложения, осторожно, без категоричных медицинских рекомендаций.
"""

CHECKIN_SYSTEM = """Ты анализируешь сообщение пожилого человека (часто расшифровку голосового) для его взрослых детей.
Оцени не только факты, но и эмоциональный тон по словам и манере речи.
Верни строго JSON:
{
  "kind": "checkin" | "doctor_request" | "help",
  "mood_summary": "очень краткая оценка самочувствия (до 10 слов)",
  "details": "суть сообщения одной-двумя фразами; для doctor_request — какой врач и пожелания по времени",
  "tone": "cheerful" | "calm" | "tired" | "anxious" | "sad" | "irritated" | "confused",
  "tone_note": "короткое пояснение, почему такой тон (до 12 слов)",
  "symptoms": ["головная боль", "..."],
  "vitals": {"systolic": null, "diastolic": null, "pulse": null, "sugar": null, "temperature": null}
}
kind = "help", если человек сообщает о резком ухудшении, падении, боли в груди, потере ориентации и т.п.
kind = "doctor_request", если человек хочет записаться к врачу. Иначе kind = "checkin".
vitals — только явно названные числа (давление "120 на 80" → systolic 120, diastolic 80), иначе null.
"""

COMMAND_SYSTEM = """Ты — помощник семьи, который меняет расписание приёма лекарств пожилого родителя
по сообщению взрослого ребёнка. Сегодня {today} ({weekday}), сейчас {now}.
Текущие назначения (id, название, дозировка, время, инструкции, для кого):
{meds}
Родители в семье (id, имя):
{parents}

Верни строго JSON:
{{
  "actions": [ ... ],
  "reply": "краткое человеческое описание того, что будет сделано (1-2 предложения)"
}}
Возможные действия:
- {{"type": "skip_dose", "medication_id": 1, "date": "YYYY-MM-DD", "time": "HH:MM"}} — разово отменить приём (time — одно из времён этого лекарства; если не уточнено, какой — перечисли несколько skip_dose)
- {{"type": "set_times", "medication_id": 1, "times": ["HH:MM"]}} — постоянно изменить время приёма
- {{"type": "set_dosage", "medication_id": 1, "dosage": "..."}}
- {{"type": "set_instructions", "medication_id": 1, "instructions": "..."}}
- {{"type": "add_medication", "name": "...", "dosage": "...", "times": ["HH:MM"], "instructions": "...", "parent_id": 5}} — parent_id из списка родителей, если понятно, для кого лекарство (мама/папа/по имени); иначе null — для всех родителей
- {{"type": "remove_medication", "medication_id": 1}}
- {{"type": "add_event", "title": "Кардиолог", "datetime": "YYYY-MM-DD HH:MM"}} — визит к врачу или другое событие, о котором надо напомнить родителю
Правила:
- Каждая просьба в сообщении — отдельное действие. Если упомянут визит к врачу, анализы или поездка с датой/временем,
  ОБЯЗАТЕЛЬНО добавь add_event (даже если в том же сообщении есть отмена приёма).
- reply описывает только те действия, которые есть в списке actions.
- Используй только medication_id из списка. Сопоставляй по смыслу: "мочегонное" — диуретик (например, фуросемид, индапамид, гидрохлоротиазид).
- "утренний приём" — время до 12:00, "вечерний" — после 17:00.
- Если сообщение — просто разговор и не требует изменений, верни "actions": [] и в reply коротко ответь.
- Если неясно, к какому лекарству относится просьба, верни "actions": [] и в reply задай уточняющий вопрос.
"""

SOS_SYSTEM = """Пожилой человек нажал тревожную кнопку. Составь для взрослых детей очень короткую памятку
для звонка (до 6 пунктов, каждый до 12 слов): что спросить в первую очередь и когда звонить 103/112.
Учитывай контекст: принимаемые лекарства и последние жалобы. Без markdown, пункты начинай с «•».
Не ставь диагнозов.
"""

REPORT_SYSTEM = """Ты пишешь короткий тёплый вечерний отчёт для взрослых детей о дне их пожилого родителя.
Пиши на русском, 3-6 предложений, без markdown-разметки (можно эмодзи).
Опиши: какие лекарства приняты, какие пропущены, самочувствие по сообщениям, на что обратить внимание.
Отдельно отметь эмоциональный тон: если сегодня тон тревожнее или устало, чем обычно за прошлую неделю,
скажи об этом прямо одной фразой (например: «Сегодня мама звучала более уставшей, чем обычно, жаловалась на головную боль»).
Не ставь диагнозов и не давай медицинских назначений.
"""

DOCTOR_SYSTEM = """Ты готовишь краткое нейтральное резюме дневника пациента для врача на приёме.
3-5 предложений на русском, без markdown: приверженность лечению (процент приёмов), динамика давления/пульса,
основные жалобы и их частота, заметные изменения самочувствия. Только факты из данных, без диагнозов и рекомендаций.
"""


# --------------------------------------------------------------------- utils
def _num(v: Any, lo: float, hi: float, as_int: bool = True) -> float | int | None:
    try:
        f = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if not lo <= f <= hi:
        return None
    return int(round(f)) if as_int else round(f, 1)


def normalize_vitals(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}
    out = {
        "systolic": _num(raw.get("systolic"), 60, 260),
        "diastolic": _num(raw.get("diastolic"), 30, 160),
        "pulse": _num(raw.get("pulse"), 30, 220),
        "sugar": _num(raw.get("sugar"), 1, 35, as_int=False),
        "temperature": _num(raw.get("temperature"), 34, 43, as_int=False),
    }
    if (out["systolic"] is None) != (out["diastolic"] is None) or (
        out["systolic"] is not None and out["systolic"] <= out["diastolic"]
    ):
        out["systolic"] = out["diastolic"] = None
    return out


def danger_flags(vitals: dict[str, Any]) -> list[str]:
    """Показатели, при которых детям нужен срочный звонок, а не строчка в вечерней сводке.

    Пороги консервативные и общепринятые для пожилых: гипертонический криз (≥180/110),
    гипотония (<90 верхнее), брадикардия/тахикардия в покое, гипо-/гипергликемия, высокая
    или низкая температура. Диагнозов не ставим — только просим связаться.
    """
    flags: list[str] = []
    sys_, dia = vitals.get("systolic"), vitals.get("diastolic")
    if sys_ is not None and dia is not None:
        if sys_ >= 180 or dia >= 110:
            flags.append(f"очень высокое давление {sys_}/{dia}")
        elif sys_ < 90:
            flags.append(f"низкое давление {sys_}/{dia}")
    pulse = vitals.get("pulse")
    if pulse is not None and (pulse < 45 or pulse > 120):
        flags.append(f"пульс {pulse}")
    sugar = vitals.get("sugar")
    if sugar is not None and (sugar < 3.9 or sugar > 16.7):
        flags.append(f"сахар {str(sugar).replace('.', ',')}")
    temp = vitals.get("temperature")
    if temp is not None and (temp >= 39.0 or temp < 35.0):
        flags.append(f"температура {str(temp).replace('.', ',')}")
    return flags


_DURATION_RE = re.compile(r"(\d{1,3})\s*(д|сут|нед|мес)", re.I)
_DURATION_WORDS = {"неделю": 7, "неделя": 7, "месяц": 30, "две недели": 14}


def parse_duration_days(text: str | None) -> int | None:
    """«14 дней», «2 нед.», «1 мес», «10 сут» → число дней. Бессрочное и непонятное → None."""
    low = (text or "").lower().strip()
    if not low or any(w in low for w in ("постоян", "длитель", "пожизн", "бессроч")):
        return None
    m = _DURATION_RE.search(low)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = n * (7 if unit.startswith("нед") else 30 if unit.startswith("мес") else 1)
        return days if 0 < days <= 366 else None
    for word, days in _DURATION_WORDS.items():
        if word in low:
            return days
    return None


_BP_RE = re.compile(r"\b(\d{2,3})\s*(?:/|\\|на|-)\s*(\d{2,3})\b", re.I)
_PULSE_RE = re.compile(r"пульс\D{0,10}(\d{2,3})", re.I)
_SUGAR_RE = re.compile(r"сахар\D{0,10}(\d{1,2}(?:[.,]\d)?)", re.I)
_TEMP_RE = re.compile(r"температур\w*\D{0,10}(3\d(?:[.,]\d)?|4[0-2](?:[.,]\d)?)", re.I)


def extract_vitals(text: str) -> dict[str, Any]:
    """Детерминированное извлечение показателей из текста — работает и без ИИ."""
    raw: dict[str, Any] = {}
    low = text.lower()
    bp = _BP_RE.search(low)
    if bp and ("давлен" in low or "/" in bp.group(0) or " на " in bp.group(0)):
        raw["systolic"], raw["diastolic"] = bp.group(1), bp.group(2)
    for key, rx in (("pulse", _PULSE_RE), ("sugar", _SUGAR_RE), ("temperature", _TEMP_RE)):
        m = rx.search(low)
        if m:
            raw[key] = m.group(1)
    return normalize_vitals(raw)


_TONE_WORDS = [
    ("anxious", r"страшн|боюсь|тревож|волну|паник|не знаю что делать"),
    ("tired", r"устал|сил нет|нет сил|вялая|вялый|сонн|разбит"),
    ("sad", r"грустн|одиноко|тоскл|плачу|никому не нужн"),
    ("irritated", r"надоел|раздража|достал|злюсь"),
    ("confused", r"забыл[аи]? где|не помню|запутал|не понимаю"),
    ("cheerful", r"отлично|прекрасно|замечательно|радост|весел"),
]
_SYMPTOM_WORDS = {
    "головная боль": r"голова болит|болит голова|головн\w* бол",
    "головокружение": r"кружится голова|голова кружится|головокруж",
    "боль в груди": r"боль в груди|болит сердце|давит в груди",
    "слабость": r"слабост",
    "боль в суставах": r"суставы|колено болит|болят ноги|спина болит",
    "плохой сон": r"не спал|не спала|бессонн|плохо спал",
    "тошнота": r"тошнит|тошнот",
}


def heuristic_tone(text: str) -> tuple[str, list[str]]:
    low = text.lower()
    tone = next((code for code, rx in _TONE_WORDS if re.search(rx, low)), "calm")
    symptoms = [name for name, rx in _SYMPTOM_WORDS.items() if re.search(rx, low)]
    if tone == "calm" and symptoms:
        tone = "tired"
    return tone, symptoms


def normalize_medications(data: dict[str, Any]) -> dict[str, Any]:
    """Приводит ответ модели к безопасной структуре."""
    meds = []
    for m in data.get("medications") or []:
        if not isinstance(m, dict) or not str(m.get("name", "")).strip():
            continue
        meds.append(
            {
                "name": str(m["name"]).strip(),
                "dosage": str(m.get("dosage") or "").strip(),
                "times": normalize_times(m.get("times")) or ["09:00"],
                "instructions": str(m.get("instructions") or "").strip(),
                "duration": str(m.get("duration") or "").strip(),
                "needs_check": bool(m.get("needs_check")),
                "note": str(m.get("note") or "").strip(),
            }
        )
    return {
        "medications": meds,
        "compatibility_notes": str(data.get("compatibility_notes") or "").strip(),
        "source_notes": str(data.get("source_notes") or "").strip(),
    }


def normalize_times(times: Any) -> list[str]:
    if not isinstance(times, list):
        return []
    out = set()
    for t in times:
        if isinstance(t, str):
            t = t.strip().replace(".", ":").zfill(5)
            if TIME_RE.match(t):
                out.add(t)
    return sorted(out)


def normalize_actions(
    actions: Any, med_ids: set[int], parent_ids: set[int] | None = None
) -> list[dict[str, Any]]:
    """Отбрасывает действия с несуществующими id и некорректными данными."""
    out: list[dict[str, Any]] = []
    for a in actions if isinstance(actions, list) else []:
        if not isinstance(a, dict):
            continue
        t = a.get("type")
        mid = a.get("medication_id")
        mid = int(mid) if isinstance(mid, (int, str)) and str(mid).isdigit() else None
        if t == "skip_dose" and mid in med_ids and DATE_RE.match(str(a.get("date", ""))):
            times = normalize_times([a.get("time", "")])
            if times:
                out.append({"type": t, "medication_id": mid, "date": a["date"], "time": times[0]})
        elif t == "set_times" and mid in med_ids:
            times = normalize_times(a.get("times"))
            if times:
                out.append({"type": t, "medication_id": mid, "times": times})
        elif t in {"set_dosage", "set_instructions"} and mid in med_ids:
            field = "dosage" if t == "set_dosage" else "instructions"
            out.append({"type": t, "medication_id": mid, field: str(a.get(field) or "").strip()})
        elif t == "remove_medication" and mid in med_ids:
            out.append({"type": t, "medication_id": mid})
        elif t == "add_medication" and str(a.get("name") or "").strip():
            out.append({
                "type": t, "name": str(a["name"]).strip(), "dosage": str(a.get("dosage") or "").strip(),
                "times": normalize_times(a.get("times")) or ["09:00"],
                "instructions": str(a.get("instructions") or "").strip(),
                "parent_id": _int_or_none(a.get("parent_id")) if _int_or_none(a.get("parent_id")) in (parent_ids or set()) else None,
            })
        elif t == "add_event" and str(a.get("title") or "").strip():
            try:
                dt = datetime.strptime(str(a.get("datetime", "")).strip(), "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            out.append({"type": t, "title": str(a["title"]).strip(), "datetime": dt.strftime("%Y-%m-%d %H:%M")})
    return out


def _int_or_none(v: Any) -> int | None:
    return int(v) if isinstance(v, (int, str)) and str(v).isdigit() else None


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
                "duration": "",
                "needs_check": False,
                "note": "",
            }
        )
    return {"medications": meds, "compatibility_notes": "", "source_notes": ""}


SOS_FALLBACK = (
    "• Спросите, где мама сейчас и одна ли она.\n"
    "• Что случилось: упала, боль, слабость, не может найти дорогу?\n"
    "• Может ли говорить и двигать руками и ногами?\n"
    "• Боль в груди, онемение, спутанная речь — сразу 103 или 112.\n"
    "• Попросите не вставать резко и держать телефон при себе.\n"
    "• Если не отвечает на звонок — звоните соседям или 112."
)

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


class AIService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = (
            AsyncOpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url)
            if settings.openai_api_key else None
        )
        # Голос: отдельный ключ, либо тот же клиент, если это прямой OpenAI (OpenRouter не умеет Whisper/TTS)
        if settings.audio_api_key:
            self.audio_client: AsyncOpenAI | None = AsyncOpenAI(
                api_key=settings.audio_api_key, base_url=settings.audio_base_url
            )
        elif self.client is not None and not settings.uses_openrouter:
            self.audio_client = self.client
        else:
            self.audio_client = None
        model = settings.text_model
        if settings.uses_openrouter and "/" not in model:
            model = f"openai/{model}"  # OpenRouter называет модели с префиксом провайдера
        self.text_model = model

    @property
    def enabled(self) -> bool:
        return self.client is not None

    @property
    def voice_enabled(self) -> bool:
        return self.audio_client is not None

    async def _json(self, system: str, user_content: Any) -> dict[str, Any]:
        assert self.client is not None
        resp = await self.client.chat.completions.create(
            model=self.text_model,
            response_format={"type": "json_object"},
            temperature=0.2,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user_content}],
        )
        return json.loads(resp.choices[0].message.content or "{}")

    async def _text(self, system: str, user: str, temperature: float = 0.4) -> str | None:
        if not self.enabled:
            return None
        assert self.client is not None
        try:
            resp = await self.client.chat.completions.create(
                model=self.text_model,
                temperature=temperature,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            )
            return (resp.choices[0].message.content or "").strip() or None
        except Exception:
            log.exception("Text generation failed")
            return None

    # ------------------------------------------------------- prescriptions
    async def parse_prescription(
        self,
        text: str | None = None,
        images: list[bytes] | None = None,
        existing: list[str] | None = None,
    ) -> dict[str, Any]:
        existing_txt = ", ".join(existing or []) or "нет"
        if not self.enabled:
            if images:
                raise RuntimeError("Распознавание фото требует OPENAI_API_KEY")
            return fallback_parse(text or "")

        intro = f"Уже принимаемые препараты: {existing_txt}.\n"
        if images:
            content: Any = [{
                "type": "text",
                "text": intro + f"Разбери назначения с фото ({len(images)} шт.) рецепта или выписки."
                + (f"\nКомментарий: {text}" if text else ""),
            }]
            for img in images:
                b64 = base64.b64encode(img).decode()
                content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"}})
        else:
            content = intro + "Назначения:\n" + (text or "")
        return normalize_medications(await self._json(PARSE_SYSTEM, content))

    # ------------------------------------------------------------- voice
    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        if not self.voice_enabled:
            raise RuntimeError("Распознавание голоса требует ключ OpenAI (AUDIO_API_KEY или OPENAI_API_KEY)")
        assert self.audio_client is not None
        resp = await self.audio_client.audio.transcriptions.create(
            model=self.settings.stt_model, file=(filename, audio), language="ru"
        )
        return resp.text.strip()

    async def tts(self, text: str) -> bytes | None:
        """Озвучка в OGG/Opus — формат голосовых сообщений Telegram. None при ошибке."""
        if not self.voice_enabled:
            return None
        assert self.audio_client is not None
        try:
            resp = await self.audio_client.audio.speech.create(
                model=self.settings.tts_model,
                voice=self.settings.tts_voice,
                input=text,
                response_format="opus",
            )
            return resp.content
        except Exception:  # озвучка — бонус, напоминание должно уйти в любом случае
            log.exception("TTS failed")
            return None

    # ----------------------------------------------------------- checkins
    async def analyze_checkin(self, text: str, hint: str | None = None) -> dict[str, Any]:
        """Факты + эмоциональный тон + симптомы + показатели. Всегда возвращает полный словарь."""
        default_kind = hint or "checkin"
        h_tone, h_symptoms = heuristic_tone(text)
        base_vitals = extract_vitals(text)
        result: dict[str, Any] = {
            "kind": default_kind, "mood_summary": "", "details": text,
            "tone": h_tone, "tone_note": "", "symptoms": h_symptoms, "vitals": base_vitals,
        }
        if not self.enabled:
            return result
        try:
            prefix = ""
            if hint:
                button = "Запись к врачу" if hint == "doctor_request" else "Как самочувствие"
                prefix = f"(Человек нажал кнопку «{button}».)\n"
            data = await self._json(CHECKIN_SYSTEM, prefix + text)
        except Exception:
            log.exception("Check-in analysis failed")
            return result
        if data.get("kind") in {"checkin", "doctor_request", "help"}:
            result["kind"] = data["kind"]
        if data.get("tone") in TONES:
            result["tone"] = data["tone"]
        result["mood_summary"] = str(data.get("mood_summary") or "").strip()
        result["details"] = str(data.get("details") or text).strip()
        result["tone_note"] = str(data.get("tone_note") or "").strip()
        if isinstance(data.get("symptoms"), list):
            result["symptoms"] = [str(s).strip() for s in data["symptoms"] if str(s).strip()][:8]
        ai_vitals = normalize_vitals(data.get("vitals") if isinstance(data.get("vitals"), dict) else {})
        # регулярка надёжнее для явно названных чисел; ИИ дополняет пропуски
        result["vitals"] = {k: base_vitals[k] if base_vitals[k] is not None else ai_vitals[k] for k in base_vitals}
        return result

    # --------------------------------------------------- family commands
    async def interpret_command(
        self, text: str, meds: list[dict[str, Any]], now: datetime,
        parents: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("Изменение расписания текстом требует OPENAI_API_KEY")
        parents = parents or []
        names = {p["id"]: p["full_name"] for p in parents}
        meds_txt = "\n".join(
            f"- id={m['id']}: {m['name']} {m['dosage']}, время {', '.join(m['schedule_times'])}, "
            f"{m['instructions'] or '—'}, для: {names.get(m.get('parent_id'), 'всех родителей')}"
            for m in meds
        ) or "(назначений нет)"
        parents_txt = "\n".join(f"- id={p['id']}: {p['full_name']}" for p in parents) or "(родители не подключены)"
        system = COMMAND_SYSTEM.format(
            today=now.strftime("%Y-%m-%d"), weekday=WEEKDAYS[now.weekday()],
            now=now.strftime("%H:%M"), meds=meds_txt, parents=parents_txt,
        )
        data = await self._json(system, text)
        return {
            "actions": normalize_actions(data.get("actions"), {m["id"] for m in meds}, set(names)),
            "reply": str(data.get("reply") or "").strip(),
        }

    # ----------------------------------------------------------- reports
    async def sos_call_script(self, parent_name: str, meds: list[str], recent: list[str]) -> str:
        text = await self._text(
            SOS_SYSTEM,
            f"Родитель: {parent_name}\nЛекарства: {', '.join(meds) or 'нет данных'}\n"
            f"Последние сообщения о самочувствии: {'; '.join(recent) or 'нет'}",
            temperature=0.2,
        )
        return text or SOS_FALLBACK

    async def evening_report(
        self, parent_names: str, logs_text: str, checkins_text: str, baseline_text: str = ""
    ) -> str | None:
        return await self._text(
            REPORT_SYSTEM,
            f"Родитель: {parent_names}\n\nПриём лекарств:\n{logs_text}\n\n"
            f"Сообщения о самочувствии сегодня (с эмоциональным тоном):\n{checkins_text}\n\n"
            f"Обычный тон за прошлую неделю: {baseline_text or 'нет данных'}",
            temperature=0.5,
        )

    async def doctor_summary(self, data_text: str) -> str | None:
        return await self._text(DOCTOR_SYSTEM, data_text, temperature=0.2)
