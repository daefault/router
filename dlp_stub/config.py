"""Настройки заглушки DLP для interop K2 1.0.0."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _str(name: str, default: str) -> str:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть числом, получено: {raw!r}") from exc


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть целым числом, получено: {raw!r}") from exc


@dataclass(frozen=True)
class StubSettings:
    mode: str  # allow | mask | fail | hang | unavailable
    token: str
    processing_s: float
    result_ttl_s: float
    tombstone_ttl_s: float
    max_fragments: int
    max_body_bytes: int
    max_text_bytes: int
    log_level: str

    @classmethod
    def from_env(cls) -> StubSettings:
        return cls(
            mode=_str("DLP_STUB_MODE", "mask"),
            token=_str("DLP_TOKEN", "local-dlp-token"),
            processing_s=_float("DLP_PROCESSING_S", 1.0),
            result_ttl_s=_float("DLP_RESULT_TTL_S", 1800.0),
            tombstone_ttl_s=_float("DLP_TOMBSTONE_TTL_S", 86400.0),
            max_fragments=_int("DLP_MAX_FRAGMENTS", 25),
            max_body_bytes=_int("DLP_MAX_BODY_BYTES", 524288),
            max_text_bytes=_int("DLP_MAX_TEXT_BYTES", 65536),
            log_level=_str("LOG_LEVEL", "INFO"),
        )
