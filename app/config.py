"""Настройки Router.

Значения читаются из переменных окружения (см. .env.example; docker-compose
передаёт их сервисам сам). Лимиты и таймауты задаются настройками и не
зашиваются в обработчики.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    # Подключения
    redis_url: str = "redis://localhost:6379/0"
    queue_key: str = "router:queue"
    dlp_base_url: str = "http://localhost:8001"
    dlp_token: str = "local-dlp-token"
    dlp_ca_file: Path | None = None
    dlp_verify: bool = True

    # Очередь и лимиты приёма
    max_queue_length: int = Field(default=100, ge=1)
    max_body_bytes: int = Field(default=512 * 1024, ge=1)
    max_text_bytes: int = Field(default=64 * 1024, ge=1)
    max_context_messages: int = Field(default=20, ge=1)
    max_attachments: int = Field(default=4, ge=1)

    # Таймауты и опрос DLP
    queue_wait_timeout_s: float = Field(default=30.0, gt=0)
    operation_deadline_s: float = Field(default=180.0, gt=0)
    dlp_task_deadline_s: float = Field(default=20.0, gt=0)
    dlp_poll_start_s: float = Field(default=0.25, gt=0)
    dlp_poll_max_s: float = Field(default=1.0, gt=0)
    dlp_poll_jitter: float = Field(default=0.2, ge=0, le=1)
    dlp_http_timeout_s: float = Field(default=5.0, gt=0)
    dlp_ready_timeout_s: float = Field(default=2.0, gt=0)

    # Повторы и хранение
    router_hmac_key: str = "local-router-hmac-key-v1"
    replay_ttl_s: int = Field(default=24 * 60 * 60, ge=1)
    request_raw_ttl_s: int = Field(default=600, ge=1)
    result_ttl_s: int = Field(default=600, ge=1)

    log_level: str = "INFO"

    @field_validator("dlp_ca_file", mode="before")
    @classmethod
    def _empty_ca_file(cls, value: object) -> object:
        if value in ("", None):
            return None
        return value

    @classmethod
    def from_env(cls) -> Settings:
        return cls()
