"""Конфигурация приложения. Всё читается из .env."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env",
        env_file_encoding="utf-8-sig",
        extra="ignore",
    )

    bot_token: str = Field(alias="BOT_TOKEN")
    tg_api_ip_fallback: str = Field("", alias="TG_API_IP_FALLBACK")
    tg_api_proxy: str = Field("", alias="TG_API_PROXY")

    asr_model: str = Field("small", alias="ASR_MODEL")
    asr_device: str = Field("cpu", alias="ASR_DEVICE")
    asr_compute_type: str = Field("int8", alias="ASR_COMPUTE_TYPE")
    asr_language: str = Field("", alias="ASR_LANGUAGE")
    asr_workers: int = Field(1, alias="ASR_WORKERS")
    asr_beam_size: int = Field(1, alias="ASR_BEAM_SIZE")
    models_dir: Path = Field(ROOT / "models", alias="MODELS_DIR")

    max_voice_seconds: int = Field(600, alias="MAX_VOICE_SECONDS")
    rate_per_user_minute: int = Field(3, alias="RATE_PER_USER_MINUTE")
    rate_per_user_hour: int = Field(20, alias="RATE_PER_USER_HOUR")
    global_concurrency: int = Field(2, alias="RATE_GLOBAL_CONCURRENCY")

    allowed_user_ids: str = Field("", alias="ALLOWED_USER_IDS")

    db_path: Path = Field(ROOT / "data" / "voice2text.db", alias="DB_PATH")
    log_level: str = Field("INFO", alias="LOG_LEVEL")
    max_message_chars: int = Field(4096, alias="MAX_MESSAGE_CHARS")
    transcript_ttl_hours: int = Field(24, alias="TRANSCRIPT_TTL_HOURS")
    gpu_actions: bool = Field(False, alias="GPU_ACTIONS")

    @field_validator("asr_language")
    @classmethod
    def _empty_to_none(cls, v: str) -> str:
        return v.strip()

    @property
    def api_ip_fallback(self) -> str | None:
        return self.tg_api_ip_fallback.strip() or None

    @property
    def language(self) -> str | None:
        return self.asr_language or None

    @property
    def whitelist(self) -> set[int]:
        raw = self.allowed_user_ids.strip()
        if not raw:
            return set()
        return {int(x) for x in raw.split(",") if x.strip()}

    def is_allowed(self, user_id: int | None) -> bool:
        if not self.whitelist:
            return True
        return user_id in self.whitelist


settings = Settings()  # type: ignore[call-arg]
