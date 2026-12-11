"""Настройки заглушки DLP.

DLP хранит результат 30 минут после done (K2 v1.1.0); кандидаты RFC-K2-001
помечены в .env.example как черновые ("на утверждение").
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть числом, получено: {raw!r}") from exc


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть целым числом, получено: {raw!r}") from exc


@dataclass(frozen=True)
class StubSettings:
    mode: str                    # allow | mask | block | fail | hang | unavailable
    processing_s: float          # сколько задача висит в pending перед done
    result_ttl_s: float          # хранение результата после done (K2: 30 минут)
    tombstone_ttl_s: float       # 410 отдаётся до expires+tombstone, потом 404 (RFC-K2-001)
    max_text_bytes: int          # TEXT_TOO_LARGE (кандидат RFC-K2-001: >= 65560)
    log_level: str

    @classmethod
    def from_env(cls) -> "StubSettings":
        return cls(
            mode=_str("DLP_STUB_MODE", "mask"),
            processing_s=_float("DLP_PROCESSING_S", 1.0),
            result_ttl_s=_float("DLP_RESULT_TTL_S", 1800.0),
            tombstone_ttl_s=_float("DLP_TOMBSTONE_TTL_S", 86400.0),
            max_text_bytes=_int("DLP_MAX_TEXT_BYTES", 65560),
            log_level=_str("LOG_LEVEL", "INFO"),
        )
