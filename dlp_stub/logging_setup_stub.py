"""Настройка логов заглушки DLP (тот же формат, что у Router).

Правило: в логах нет текста пользователя и карты замен (K2 v1.1.0, пункт 4).
"""
from __future__ import annotations

import logging
import sys

FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=FORMAT,
        stream=sys.stdout,
        force=True,
    )
