"""Единые настройки API и воркера. Имена переменных описаны в .env.example."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class RouterSettings(BaseSettings):
    # Поля без validation_alias читаются с префиксом ROUTER_, остальные - по указанному имени.
    model_config = SettingsConfigDict(
        env_prefix="ROUTER_",
        env_file=".env",
        extra="ignore",
        frozen=True,
        populate_by_name=True,
    )

    service_name: str = "router"
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")

    # Секреты. Значения по умолчанию синтетические, только для локального запуска.
    k1_service_token: str = "SYNTHETIC-K1-SERVICE-TOKEN"
    hmac_key: str = Field(default="local-router-hmac-key-v1", min_length=1)

    # Хранилища: временное без записи на диск и постоянное с AOF.
    redis_ephemeral_url: str = Field(
        default="redis://localhost:6379/0", validation_alias="REDIS_EPHEMERAL_URL"
    )
    redis_durable_url: str = Field(
        default="redis://localhost:6381/0", validation_alias="REDIS_DURABLE_URL"
    )

    # Адаптер K3 и каталог
    provider_id: str = "mock"
    provider_adapter: str = "mock"
    models_config: str | None = None

    # Спринт 2 / M2: одна модель из настроек
    default_model_id: str = "demo-model"
    default_max_output_tokens: int = 1024

    # Лимиты приёма. 20 сообщений и 4 файла - потолок K1 и K2, поднять его настройкой нельзя.
    k1_max_raw_json_bytes: int = Field(
        default=512 * 1024, ge=1, validation_alias="MAX_BODY_BYTES"
    )
    k1_max_total_text_bytes: int = Field(
        default=64 * 1024, ge=1, le=64 * 1024, validation_alias="MAX_TEXT_BYTES"
    )
    max_context_messages: int = Field(
        default=20, ge=1, le=20, validation_alias="MAX_CONTEXT_MESSAGES"
    )
    max_attachments: int = Field(default=4, ge=1, le=4, validation_alias="MAX_ATTACHMENTS")
    max_pending_jobs: int = Field(default=100, ge=1, validation_alias="MAX_QUEUE_LENGTH")

    # Сроки, секунды
    queue_wait_timeout_seconds: float = Field(
        default=30.0, gt=0, validation_alias="QUEUE_WAIT_TIMEOUT_S"
    )
    operation_deadline_seconds: float = Field(
        default=180.0, gt=0, validation_alias="OPERATION_DEADLINE_S"
    )
    request_ttl_seconds: int = Field(default=600, ge=1, validation_alias="REQUEST_RAW_TTL_S")
    result_ttl_seconds: int = Field(default=600, ge=1, validation_alias="RESULT_TTL_S")
    dedup_tombstone_ttl_seconds: int = Field(default=86400, ge=1, validation_alias="REPLAY_TTL_S")

    # Воркер
    worker_concurrency: int = Field(default=8, ge=1, le=64)
    worker_lease_seconds: float = Field(default=15.0, gt=0)

    # DLP
    dlp_base_url: str = Field(default="http://localhost:8001", validation_alias="DLP_BASE_URL")
    dlp_token: str = Field(default="local-dlp-token", validation_alias="DLP_TOKEN")
    dlp_verify: bool = Field(default=True, validation_alias="DLP_VERIFY")
    dlp_ca_file: Path | None = Field(default=None, validation_alias="DLP_CA_FILE")
    dlp_deadline_seconds: float = Field(
        default=20.0, gt=0, validation_alias="DLP_TASK_DEADLINE_S"
    )
    dlp_poll_start_seconds: float = Field(
        default=0.25, gt=0, validation_alias="DLP_POLL_START_S"
    )
    dlp_poll_max_seconds: float = Field(default=1.0, gt=0, validation_alias="DLP_POLL_MAX_S")
    dlp_poll_jitter: float = Field(default=0.2, ge=0, le=1, validation_alias="DLP_POLL_JITTER")
    dlp_http_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="DLP_HTTP_TIMEOUT_S"
    )
    dlp_ready_timeout_seconds: float = Field(
        default=2.0, gt=0, validation_alias="DLP_READY_TIMEOUT_S"
    )

    @field_validator("dlp_ca_file", "models_config", mode="before")
    @classmethod
    def _empty_as_none(cls, value: object) -> object:
        return None if value == "" else value
