"""Операция Router: состояния, отпечаток, правила повтора и аренда задачи."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import json
from typing import Any, Literal

from app.domain.models import RouterJob, TerminalResult

OperationState = Literal["queued", "running", "dispatching", "terminal"]
ViewStatus = Literal[
    "miss",  # записи нет или её срок вышел
    "created",
    "queue_full",
    "not_found",  # запись принадлежит другому пользователю
    "conflict",
    "pending",
    "terminal",
    "expired",  # результат уже удалён, защита от повторов ещё действует
]


@dataclass(frozen=True)
class OperationRecord:
    """Состояние операции без текста: только это попадает в постоянный Redis."""

    request_id: str
    chat_id: str
    actor_id: str
    fingerprint: str
    created_at: datetime
    state: OperationState = "queued"
    generation: int = 0
    dispatch_generation: int | None = None
    snapshot_ref: str = ""
    answer_ref: str = ""
    finished_at: datetime | None = None
    result: TerminalResult | None = None  # без поля answer


@dataclass(frozen=True)
class OperationView:
    """Что API отвечает на повтор, на GET или на постановку в очередь."""

    status: ViewStatus
    chat_id: str = ""
    result: TerminalResult | None = None


@dataclass(frozen=True)
class JobLease:
    """Задача, которую держит один обработчик. Номер поколения проверяет каждая запись."""

    request_id: str
    chat_id: str
    entry_id: str
    consumer: str
    generation: int
    state: OperationState  # состояние до захвата: показывает, где остановился прошлый обработчик
    created_at: datetime
    job: RouterJob | None  # None: снимок потерян вместе с временным Redis
    saved_result: TerminalResult | None = None  # готовый ответ прошлого поколения
    snapshot_ref: str = ""


def request_fingerprint(payload: Mapping[str, Any], key: str) -> str:
    """HMAC-SHA256 снимка. Значения по умолчанию должны быть уже подставлены."""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hmac.new(key.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()


def classify(
    record: OperationRecord | None,
    *,
    actor_id: str,
    fingerprint: str | None,
    now: datetime,
    replay_ttl: timedelta,
    result_ttl: timedelta,
) -> ViewStatus:
    """Порядок из базы: владелец, затем содержимое, затем срок результата.

    fingerprint=None означает GET: содержимое сравнивать не с чем.
    """
    if record is None or record.created_at + replay_ttl <= now:
        return "miss"
    if record.actor_id != actor_id:
        return "not_found"
    if fingerprint is not None and not hmac.compare_digest(record.fingerprint, fingerprint):
        return "conflict"
    if record.state != "terminal":
        return "pending"
    if record.finished_at is None or record.finished_at + result_ttl <= now:
        return "expired"
    return "terminal"
