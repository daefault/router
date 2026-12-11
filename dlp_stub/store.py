"""Хранилище задач заглушки DLP в памяти процесса.

Жизненный цикл (K2 v1.1.0 + кандидаты RFC-K2-001):
  pending -> (через DLP_PROCESSING_S) -> done | failed
  done хранится DLP_RESULT_TTL_S (по K2 - 30 минут), после этого
  GET отдаёт 410 TASK_EXPIRED (tombstone), ещё через DLP_TOMBSTONE_TTL_S
  (24 ч) запись удаляется и GET отдаёт 404 TASK_NOT_FOUND.

Статус вычисляется лениво (по ready_at), поэтому заглушка не зависит от
фоновых задач и переживает перезапуск тестов. Текст хранится в памяти
процесса и никогда не попадает в логи.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

from . import detector


class TaskConflictError(Exception):
    """Тот же task_id с другим текстом -> 409 TASK_ID_CONFLICT."""


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TaskStore:
    def __init__(
        self,
        mode: str,
        processing_s: float,
        result_ttl_s: float,
        tombstone_ttl_s: float,
        max_text_bytes: int,
    ) -> None:
        if mode not in ("allow", "mask", "block", "fail", "hang", "unavailable"):
            raise ValueError(f"Неизвестный режим заглушки DLP: {mode}")
        self._mode = mode
        self._processing_s = processing_s
        self._result_ttl_s = result_ttl_s
        self._tombstone_ttl_s = tombstone_ttl_s
        self._max_text_bytes = max_text_bytes
        self._tasks: dict[str, dict] = {}
        self._lock = threading.Lock()

    # --- проверка текста (валидация, 400/422/413) ---------------------------

    def validate_text(self, text) -> str | None:
        """Возвращает код ошибки или None, если текст валиден."""
        if text is None:
            return "INVALID_REQUEST"
        if not isinstance(text, str):
            return "VALIDATION_ERROR"
        if len(text.encode("utf-8")) > self._max_text_bytes:
            return "TEXT_TOO_LARGE"
        return None

    # --- создание задачи ----------------------------------------------------

    def create_task(self, task_id: str, text: str) -> dict:
        """Создаёт задачу или возвращает текущее состояние для повтора.

        POST /v1/mask: новая задача -> {"task_id","status":"pending"};
        тот же task_id с тем же текстом -> текущее состояние (кандидат
        RFC-K2-001: 200 current result); с другим текстом -> 409 (исключение).
        """
        now = time.time()
        with self._lock:
            existing = self._tasks.get(task_id)
            if existing is not None:
                if existing["text"] != text:
                    raise TaskConflictError(task_id)
                return self._state(existing, time.time())
            task = {
                "task_id": task_id,
                "text": text,
                "created_at": now,
                # hang: задача навсегда остаётся pending (для проверки TIMEOUT у Router)
                "ready_at": None if self._mode == "hang" else now + self._processing_s,
                "outcome": self._compute_outcome(text),
            }
            self._tasks[task_id] = task
            return {"task_id": task_id, "status": "pending"}

    # --- опрос статуса ------------------------------------------------------

    def get_state(self, task_id: str) -> tuple[str, dict | None]:
        """Возвращает ("state", state) | ("expired", None) | ("not_found", None)."""
        now = time.time()
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return "not_found", None
            if task["ready_at"] is not None and now > task["ready_at"] + self._result_ttl_s + self._tombstone_ttl_s:
                del self._tasks[task_id]
                return "not_found", None
            if task["ready_at"] is not None and now > task["ready_at"] + self._result_ttl_s:
                return "expired", None
            return "state", self._state(task, now)

    # --- внутреннее ---------------------------------------------------------

    def _compute_outcome(self, text: str) -> dict:
        """Итог проверки по режиму заглушки. Вердикты K2: allow, mask, block.

        Для hang итог не нужен (задача навсегда pending), но вычисляется
        заранее, чтобы не хранить два пути вычисления статуса.
        """
        if self._mode == "fail":
            return {
                "kind": "failed",
                "error": {"code": "PROCESSING_ERROR", "message": "Unable to process text"},
            }
        if self._mode == "hang":
            return self._allow_outcome(text)
        entities = detector.detect(text)
        if self._mode == "allow":
            return self._allow_outcome(text)
        if self._mode == "mask":
            if not entities:
                return self._allow_outcome(text)
            return self._mask_outcome(text, entities)
        if self._mode == "block":
            if not entities:
                return self._allow_outcome(text)
            return self._block_outcome(entities)
        raise AssertionError(f"Неожиданный режим: {self._mode}")

    @staticmethod
    def _empty_incident() -> dict:
        return {"detected": False, "entity_counts": {}, "policy_ids": [], "blocked_entity_types": []}

    def _allow_outcome(self, text: str) -> dict:
        return {
            "kind": "done",
            "verdict": "allow",
            "masked_text": text,
            "placeholder_map": {},
            "incident": self._empty_incident(),
            "block_reason_code": None,
        }

    def _mask_outcome(self, text: str, entities: list[detector.Entity]) -> dict:
        masked, placeholder_map, entity_counts = detector.mask_text(text, entities)
        return {
            "kind": "done",
            "verdict": "mask",
            "masked_text": masked,
            "placeholder_map": placeholder_map,
            "incident": {
                "detected": True,
                "entity_counts": entity_counts,
                "policy_ids": [],
                "blocked_entity_types": [],
            },
            "block_reason_code": None,
        }

    def _block_outcome(self, entities: list[detector.Entity]) -> dict:
        entity_counts: dict[str, int] = {}
        blocked_types: list[str] = []
        for entity in entities:
            entity_counts[entity.etype] = entity_counts.get(entity.etype, 0) + 1
            if entity.etype not in blocked_types:
                blocked_types.append(entity.etype)
        return {
            "kind": "done",
            "verdict": "block",
            "masked_text": None,
            "placeholder_map": {},
            "incident": {
                "detected": True,
                "entity_counts": entity_counts,
                "policy_ids": [],
                "blocked_entity_types": blocked_types,
            },
            "block_reason_code": "DLP_POLICY",
        }

    def _state(self, task: dict, now: float) -> dict:
        outcome = task["outcome"]
        if task["ready_at"] is None or now < task["ready_at"]:
            return {"task_id": task["task_id"], "status": "pending"}
        if outcome["kind"] == "failed":
            return {
                "task_id": task["task_id"],
                "status": "failed",
                "error": outcome["error"],
            }
        # ready_at считается моментом done; результат хранится result_ttl_s (K2: 30 минут)
        expires_at = _iso(task["ready_at"] + self._result_ttl_s)
        return {
            "task_id": task["task_id"],
            "status": "done",
            "verdict": outcome["verdict"],
            "masked_text": outcome["masked_text"],
            "placeholder_map": outcome["placeholder_map"],
            "incident": outcome["incident"],
            "block_reason_code": outcome["block_reason_code"],
            "expires_at": expires_at,
        }
