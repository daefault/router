"""Хранилище задач заглушки DLP в памяти процесса.

Задача привязана к request_id операции (K2). Текст и результат живут только в
памяти заглушки. Pending -> done | failed; после TTL результата GET отдаёт 410,
после tombstone - 404.
"""

from __future__ import annotations

import datetime as dt
import threading
import time

from . import detector


class TaskConflictError(Exception):
    """Тот же request_id с другим содержимым -> 409."""


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TaskStore:
    def __init__(
        self,
        mode: str,
        processing_s: float,
        result_ttl_s: float,
        tombstone_ttl_s: float,
        max_fragments: int,
        max_text_bytes: int,
    ) -> None:
        if mode not in ("allow", "mask", "fail", "hang", "unavailable"):
            raise ValueError(f"Неизвестный режим заглушки DLP: {mode}")
        self._mode = mode
        self._processing_s = processing_s
        self._result_ttl_s = result_ttl_s
        self._tombstone_ttl_s = tombstone_ttl_s
        self._max_fragments = max_fragments
        self._max_text_bytes = max_text_bytes
        self._tasks: dict[str, dict[str, object]] = {}
        self._lock = threading.Lock()

    def validate_fragments(self, fragments: list[tuple[str, str]]) -> str | None:
        if len(fragments) > self._max_fragments:
            return "TOO_MANY_FRAGMENTS"
        ids = [fragment_id for fragment_id, _ in fragments]
        if len(ids) != len(set(ids)) or any(not fragment_id for fragment_id in ids):
            return "INVALID_FRAGMENTS"
        total_bytes = sum(len(text.encode("utf-8")) for _, text in fragments)
        if total_bytes > self._max_text_bytes:
            return "TEXT_TOO_LARGE"
        return None

    def create(self, request_id: str, fragments: list[tuple[str, str]]) -> dict[str, object]:
        now = time.time()
        with self._lock:
            existing = self._tasks.get(request_id)
            if existing is not None:
                if existing["fragments"] != fragments:
                    raise TaskConflictError(request_id)
                return self._state(existing, now)

            outcome = self._compute_outcome(fragments)
            task: dict[str, object] = {
                "request_id": request_id,
                "fragments": fragments,
                "created_at": now,
                "ready_at": None if self._mode == "hang" else now + self._processing_s,
                "outcome": outcome,
            }
            self._tasks[request_id] = task
            return self._state(task, now)

    def get_state(self, request_id: str) -> tuple[str, dict[str, object] | None]:
        now = time.time()
        with self._lock:
            task = self._tasks.get(request_id)
            if task is None:
                return "not_found", None
            ready_at = task["ready_at"]
            if isinstance(ready_at, float):
                if now > ready_at + self._result_ttl_s + self._tombstone_ttl_s:
                    del self._tasks[request_id]
                    return "not_found", None
                if now > ready_at + self._result_ttl_s:
                    return "expired", None
            return "state", self._state(task, now)

    def _compute_outcome(self, fragments: list[tuple[str, str]]) -> dict[str, object]:
        if self._mode == "fail":
            return {
                "kind": "failed",
                "error": {"code": "PROCESSING_ERROR", "message": "Unable to process text"},
            }
        if self._mode in ("allow", "hang"):
            return self._allow_outcome(fragments)
        if self._mode == "mask":
            return self._mask_outcome(fragments)
        raise AssertionError(f"Неожиданный режим: {self._mode}")

    def _allow_outcome(self, fragments: list[tuple[str, str]]) -> dict[str, object]:
        return {
            "kind": "done",
            "verdict": "allow",
            "fragments": [(fragment_id, text) for fragment_id, text in fragments],
            "incident": {"detected": False, "entity_counts": {}},
        }

    def _mask_outcome(self, fragments: list[tuple[str, str]]) -> dict[str, object]:
        counters: dict[str, int] = {}
        tokens: dict[tuple[str, str], str] = {}
        entity_counts: dict[str, int] = {}
        masked: list[tuple[str, str]] = []
        for fragment_id, text in fragments:
            entities = detector.detect(text)
            masked_text, counts = detector.mask_text(
                text,
                entities,
                counters=counters,
                tokens_by_value=tokens,
            )
            masked.append((fragment_id, masked_text))
            for etype, count in counts.items():
                entity_counts[etype] = entity_counts.get(etype, 0) + count
        if not entity_counts:
            return self._allow_outcome(fragments)
        return {
            "kind": "done",
            "verdict": "mask",
            "fragments": masked,
            "incident": {"detected": True, "entity_counts": entity_counts},
        }

    def _state(self, task: dict[str, object], now: float) -> dict[str, object]:
        request_id = task["request_id"]
        ready_at = task["ready_at"]
        if not isinstance(ready_at, float) or now < ready_at:
            return {"request_id": request_id, "status": "pending"}
        outcome = task["outcome"]
        assert isinstance(outcome, dict)
        expires_at = _iso(ready_at + self._result_ttl_s)
        if outcome["kind"] == "failed":
            return {
                "request_id": request_id,
                "status": "failed",
                "error": outcome["error"],
                "expires_at": expires_at,
            }
        fragments = outcome["fragments"]
        assert isinstance(fragments, list)
        return {
            "request_id": request_id,
            "status": "done",
            "verdict": outcome["verdict"],
            "fragments": [{"id": fragment_id, "text": text} for fragment_id, text in fragments],
            "incident": outcome["incident"],
            "expires_at": expires_at,
        }
