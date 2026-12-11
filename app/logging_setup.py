"""Единая настройка логов Router.

Правило DoD (пункт 4): в логах нет текста пользователя и карты замен.
Логируются только служебные поля: request_id, task_id, статусы, коды ошибок.
Правило закреплено в DoD команды; автотест на логи - задача 12 спринта
(Ходаков) и в объём задач 1, 3, 7, 10 не входит.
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
