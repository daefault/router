from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock

from app.domain.models import RouterJob, TerminalResult, utc_now


@dataclass
class _Record:
    request_id: str
    chat_id: str
    actor_id: str
    payload_hmac: str
    dedup_expires_at: datetime
    terminal: bool = False


class InMemoryJobStore:
    def __init__(
        self,
        *,
        result_ttl_seconds: int = 600,
        dedup_ttl_seconds: int = 86400,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._result_ttl = result_ttl_seconds
        self._dedup_ttl = dedup_ttl_seconds
        self._clock = clock
        self._meta: dict[str, _Record] = {}
        self._results: dict[str, tuple[TerminalResult, datetime]] = {}
        self._lock = Lock()

    def _get_live_meta(self, request_id: str, now: datetime) -> _Record | None:
        rec = self._meta.get(request_id)
        if rec is not None and rec.dedup_expires_at <= now:
            self._meta.pop(request_id, None)
            self._results.pop(request_id, None)
            return None
        return rec

    def _get_live_result(self, request_id: str, now: datetime) -> TerminalResult | None:
        item = self._results.get(request_id)
        if item is not None and item[1] > now:
            return item[0]
        return None

    def _existing_lookup(
        self, request_id: str, actor_id: str, payload_hmac: str, now: datetime
    ) -> tuple[str, TerminalResult | None] | None:
        rec = self._get_live_meta(request_id, now)
        if rec is None:
            return None
        if rec.actor_id != actor_id:
            return "not_found", None
        if rec.payload_hmac != payload_hmac:
            return "conflict", None
        if not rec.terminal:
            return "pending", None
        res = self._get_live_result(request_id, now)
        return ("terminal", res) if res is not None else ("expired", None)

    def lookup_submission(
        self, *, request_id: str, actor_id: str, payload_hmac: str
    ) -> tuple[str, TerminalResult | None]:
        now = self._clock()
        with self._lock:
            return self._existing_lookup(request_id, actor_id, payload_hmac, now) or ("miss", None)

    def create_submission(
        self, *, request_id: str, chat_id: str, actor_id: str, payload_hmac: str
    ) -> tuple[str, TerminalResult | None]:
        now = self._clock()
        with self._lock:
            existing = self._existing_lookup(request_id, actor_id, payload_hmac, now)
            if existing is not None:
                return existing
            self._meta[request_id] = _Record(
                request_id=request_id,
                chat_id=chat_id,
                actor_id=actor_id,
                payload_hmac=payload_hmac,
                dedup_expires_at=now + timedelta(seconds=self._dedup_ttl),
            )
            return "created", None

    def delete_submission(self, request_id: str) -> None:
        with self._lock:
            self._meta.pop(request_id, None)
            self._results.pop(request_id, None)

    def get_for_actor(self, request_id: str, actor_id: str) -> tuple[str, str | None, TerminalResult | None]:
        now = self._clock()
        with self._lock:
            rec = self._get_live_meta(request_id, now)
            if rec is None or rec.actor_id != actor_id:
                return "not_found", None, None
            if not rec.terminal:
                return "pending", rec.chat_id, None
            res = self._get_live_result(request_id, now)
            return ("terminal", rec.chat_id, res) if res is not None else ("expired", rec.chat_id, None)

    def get_terminal(self, request_id: str) -> TerminalResult | None:
        now = self._clock()
        with self._lock:
            return self._get_live_result(request_id, now)

    def save_terminal(self, request_id: str, result: TerminalResult) -> None:
        now = self._clock()
        with self._lock:
            rec = self._meta.get(request_id)
            if rec is not None:
                rec.terminal = True
            self._results[request_id] = (result, now + timedelta(seconds=self._result_ttl))

    def evict_result(self, request_id: str) -> None:
        with self._lock:
            self._results.pop(request_id, None)


class InMemoryQueue:
    def __init__(self, *, max_pending: int = 100) -> None:
        self._max = max(1, int(max_pending))
        self._items: deque[RouterJob] = deque()
        self._lock = Lock()

    def enqueue(self, job: RouterJob) -> None:
        with self._lock:
            if len(self._items) >= self._max:
                raise OverflowError("Queue is full")
            self._items.append(job)

    def dequeue(self) -> RouterJob | None:
        with self._lock:
            return self._items.popleft() if self._items else None

    def pending_count(self) -> int:
        with self._lock:
            return len(self._items)
