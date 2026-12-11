"""Настройки Router.

Значения читаются из переменных окружения (см. .env.example; docker-compose
передаёт их сервисам сам). Утверждённых значений лимитов и таймаутов в
документации пока нет (замечание 6 спринта S1 в BookStack, "Router_sprint1"),
поэтому заложенные по умолчанию числа — черновые и помечены в .env.example
"на утверждение архитектору". Меняются без изменения кода.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть целым числом, получено: {raw!r}") from exc


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть числом, получено: {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    # Подключения
    redis_url: str
    dlp_base_url: str          # адрес DLP в настройках (RT02, критерий 4)
    # Очередь
    queue_key: str
    max_queue_length: int      # переполненная очередь -> 429 (задача 10)
    # Лимиты
    max_text_bytes: int        # слишком большой запрос -> 413 (задача 10)
    # Таймауты и опрос DLP
    dlp_task_deadline_s: float   # зависшая задача -> failed с кодом TIMEOUT (задача 10)
    dlp_poll_interval_s: float
    dlp_http_timeout_s: float
    # Хранение (DATA_OWNERSHIP: raw <= 10 мин, результат 10 мин после terminal)
    request_raw_ttl_s: int
    result_ttl_s: int
    map_ttl_s: int
    log_level: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            redis_url=_str("REDIS_URL", "redis://localhost:6379/0"),
            dlp_base_url=_str("DLP_BASE_URL", "http://localhost:8001"),
            queue_key=_str("ROUTER_QUEUE_KEY", "router:queue"),
            max_queue_length=_int("MAX_QUEUE_LENGTH", 100),
            max_text_bytes=_int("MAX_TEXT_BYTES", 65560),
            dlp_task_deadline_s=_float("DLP_TASK_DEADLINE_S", 30.0),
            dlp_poll_interval_s=_float("DLP_POLL_INTERVAL_S", 0.5),
            dlp_http_timeout_s=_float("DLP_HTTP_TIMEOUT_S", 5.0),
            request_raw_ttl_s=_int("REQUEST_RAW_TTL_S", 600),
            result_ttl_s=_int("RESULT_TTL_S", 600),
            map_ttl_s=_int("MAP_TTL_S", 600),
            log_level=_str("LOG_LEVEL", "INFO"),
        )
