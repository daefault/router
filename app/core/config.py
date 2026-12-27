from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class RouterSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ROUTER_",
        env_file=".env",
        extra="ignore",
        frozen=True,
    )

    service_name: str = "router"
    k1_service_token: str = "SYNTHETIC-K1-SERVICE-TOKEN"
    dlp_base_url: str = "http://127.0.0.1:8082"
    dlp_service_token: str = "SYNTHETIC-DLP-SERVICE-TOKEN"

    # K3 adapter & catalog (Task 5, RT03)
    provider_id: str = "mock"
    provider_adapter: str = "mock"
    models_config: str | None = None

    # Sprint 2 / M2: single configured model (Task 8, RT04)
    default_model_id: str = "demo-model"
    default_max_output_tokens: int = 1024

    # K1 & queue limits
    k1_max_raw_json_bytes: int = 512 * 1024
    k1_max_total_text_bytes: int = 64 * 1024
    max_pending_jobs: int = 100

    # Timeouts & TTLs (seconds)
    dlp_deadline_seconds: float = 20.0
    operation_deadline_seconds: float = 180.0
    result_ttl_seconds: int = 600
    dedup_tombstone_ttl_seconds: int = 86400
