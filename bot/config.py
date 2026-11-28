"""Настройки приложения из переменных окружения / файла .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    bot_token: str
    openai_api_key: str | None
    db_path: str
    tz: ZoneInfo
    text_model: str = "gpt-4o-mini"
    stt_model: str = "whisper-1"
    tts_model: str = "tts-1"
    tts_voice: str = "nova"
    remind_after_min: int = 30
    escalate_after_min: int = 45
    evening_report_time: time = time(21, 0)
    # OpenRouter или другой OpenAI-совместимый шлюз (пусто = прямой OpenAI)
    openai_base_url: str | None = None
    # Отдельный ключ/адрес для голоса (Whisper и TTS). OpenRouter их не предоставляет,
    # поэтому при работе через OpenRouter голос включается только с ключом OpenAI здесь.
    audio_api_key: str | None = None
    audio_base_url: str | None = None

    @property
    def uses_openrouter(self) -> bool:
        return bool(self.openai_base_url and "openrouter.ai" in self.openai_base_url)


def load_settings() -> Settings:
    load_dotenv()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN не задан. Скопируйте .env.example в .env и заполните его.")
    hh, mm = os.getenv("EVENING_REPORT_TIME", "21:00").split(":")
    return Settings(
        bot_token=token,
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip() or None,
        db_path=os.getenv("DB_PATH", "data/family.db"),
        tz=ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow")),
        text_model=os.getenv("TEXT_MODEL", "gpt-4o-mini"),
        stt_model=os.getenv("STT_MODEL", "whisper-1"),
        tts_model=os.getenv("TTS_MODEL", "tts-1"),
        tts_voice=os.getenv("TTS_VOICE", "nova"),
        remind_after_min=int(os.getenv("REMIND_AFTER_MIN", "30")),
        escalate_after_min=int(os.getenv("ESCALATE_AFTER_MIN", "45")),
        evening_report_time=time(int(hh), int(mm)),
        openai_base_url=os.getenv("OPENAI_BASE_URL", "").strip() or None,
        audio_api_key=os.getenv("AUDIO_API_KEY", "").strip() or None,
        audio_base_url=os.getenv("AUDIO_BASE_URL", "").strip() or None,
    )
