from __future__ import annotations

import json
import logging
from typing import Any

ALLOWED_LOG_FIELDS: frozenset[str] = frozenset(
    {"service", "event", "request_id", "duration_ms", "status", "code"}
)

FORBIDDEN_LOG_KEYS: frozenset[str] = frozenset(
    {"text", "content", "prompt", "answer", "messages", "fragments", "body", "password", "token", "authorization"}
)


class SafeJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "service": getattr(record, "service", "router"),
            "event": getattr(record, "event", record.getMessage()),
        }
        for field in ALLOWED_LOG_FIELDS - {"service", "event"}:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def get_safe_logger(name: str = "router", level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger(name)
    if not any(getattr(h, "_is_safe_handler", False) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(SafeJsonFormatter())
        handler._is_safe_handler = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
        logger.setLevel(level.upper())
        logger.propagate = False
    return logger


def log_safe_event(
    logger: logging.Logger,
    event: str,
    *,
    service: str = "router",
    **fields: Any,
) -> None:
    forbidden = FORBIDDEN_LOG_KEYS.intersection(fields)
    if forbidden:
        raise ValueError(f"Forbidden fields in log call: {sorted(forbidden)}")
    extra: dict[str, Any] = {"service": service, "event": event}
    for key, value in fields.items():
        if key in ALLOWED_LOG_FIELDS and value is not None:
            extra[key] = value
    logger.info(event, extra=extra)
