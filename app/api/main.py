"""Минимальный API Router по K1 + лимиты и таймауты (каркас сервиса).

Состав:
  POST /v1/requests           - приём запроса, очередь Redis (задача 5, каркас)
  GET  /v1/requests/{id}      - статус и результат (K1)
  GET  /healthz, GET /readyz  - проверка "сервис жив" (задача 1)

ВНИМАНИЕ по объёму: это каркас, включённый в репозиторий Денисова потому, что
критерии задач 7 и 10 (клиент DLP в воркере; 413/429/TIMEOUT) нельзя проверить
без API и очереди. Полная реализация "Приём запроса и очередь" - задача 5
(Мальцев): расширенная проверка полей, повтор без дубля, авторизация. Здесь
только минимальная защита от дубля request_id (409) и временная привязка
владельца через служебный заголовок X-User-Id (предложение Router на S1).

Лимиты (задача 10): слишком большой запрос -> 413 REQUEST_TOO_LARGE,
переполненная очередь -> 429 QUEUE_FULL. Зависшая задача -> failed с кодом
TIMEOUT (см. app/worker/pipeline.py).

Клиент Redis создаётся лениво (redis-py подключается при первой команде),
поэтому приложение одинаково работает под uvicorn и в TestClient.
Точка входа uvicorn - app.api.asgi:app.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .. import storage
from ..config import Settings
from ..redis_client import make_redis_client
from .schemas import CreateRequest

log = logging.getLogger(__name__)

# Документация кодов K1 в OpenAPI (черновые коды см. README): обработчики
# возвращают JSONResponse напрямую, поэтому коды заданы явно - для Swagger UI.
_CREATE_RESPONSES = {
    "202": {"description": "Запрос принят в очередь: {request_id, status: pending}"},
    "409": {"description": "REQUEST_ID_CONFLICT - request_id уже занят с другим текстом"},
    "413": {"description": "REQUEST_TOO_LARGE - текст + история больше MAX_TEXT_BYTES (задача 10)"},
    "429": {"description": "QUEUE_FULL - длина очереди >= MAX_QUEUE_LENGTH (задача 10)"},
    "422": {"description": "INVALID_REQUEST - поля не прошли проверку схемы (значения полей не возвращаются)"},
}

_STATUS_RESPONSES = {
    "200": {"description": "Статус: pending | blocked (reason_code) | failed (error) | done (после задачи 9)"},
    "404": {"description": "REQUEST_NOT_FOUND - несуществующий или чужой request_id (не раскрываем существование)"},
}


def _utcnow_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


def create_app(
    settings: Optional[Settings] = None,
    redis_client=None,
    configure_logging: bool = True,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if configure_logging:
        from ..logging_setup import setup_logging

        setup_logging(settings.log_level)

    app = FastAPI(
        title="Router API (S1)",
        version="0.1.0",
        description="Минимальный каркас K1: POST/GET /v1/requests, health, лимиты 413/429",
    )
    app.state.settings = settings
    app.state.redis_injected = redis_client is not None
    app.state.redis = redis_client if redis_client is not None else make_redis_client(settings.redis_url)
    log.info(
        "router api configured dlp_base_url=%s queue=%s",
        settings.dlp_base_url,
        settings.queue_key,
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Не включаем значения полей в ответ: секреты в тексте ошибок запрещены (K1).
        locs = "; ".join(".".join(str(p) for p in err.get("loc", [])) for err in exc.errors()[:5])
        return _error(422, "INVALID_REQUEST", f"Invalid request fields: {locs}")

    @app.post("/v1/requests", status_code=202, openapi_extra={"responses": _CREATE_RESPONSES})
    def create_request(payload: CreateRequest, request: Request) -> JSONResponse:
        st: Settings = request.app.state.settings
        client = request.app.state.redis
        owner = request.headers.get("X-User-Id", "")

        # Лимит размера: текст + вся история диалога (задача 10, 413).
        total_bytes = len(payload.text.encode("utf-8")) + sum(
            len(m.content.encode("utf-8")) for m in payload.context
        )
        if total_bytes > st.max_text_bytes:
            return _error(413, "REQUEST_TOO_LARGE", "Request text is too large")

        # Минимальная защита от дубля request_id (полный повтор без дубля - задача 8).
        existing = storage.get_request(client, payload.request_id)
        if existing is not None:
            if existing.get("text_sha") == storage.text_sha(payload.text) and existing.get("owner", "") == owner:
                log.info(
                    "request repeat accepted request_id=%s status=%s",
                    payload.request_id,
                    existing.get("status"),
                )
                return JSONResponse(
                    status_code=202,
                    content={"request_id": payload.request_id, "status": existing.get("status", "pending")},
                )
            return _error(409, "REQUEST_ID_CONFLICT", "request_id already used with different content")

        # Лимит очереди (задача 10, 429).
        if storage.queue_length(client) >= st.max_queue_length:
            return _error(429, "QUEUE_FULL", "Request queue is full")

        record = storage.new_record(
            request_id=payload.request_id,
            chat_id=payload.chat_id,
            owner=owner,
            text=payload.text,
            context=[m.model_dump() for m in payload.context],
            model_preference=payload.model_preference.model_dump(),
            now_iso=_utcnow_iso(),
        )
        storage.save_request(client, record, st.request_raw_ttl_s)
        storage.enqueue(client, payload.request_id)
        log.info(
            "request accepted request_id=%s chat_id=%s bytes=%d context_msgs=%d owner_set=%s",
            payload.request_id,
            payload.chat_id,
            total_bytes,
            len(payload.context),
            bool(owner),
        )
        return JSONResponse(status_code=202, content={"request_id": payload.request_id, "status": "pending"})

    @app.get("/v1/requests/{request_id}", openapi_extra={"responses": _STATUS_RESPONSES})
    def get_request(request_id: str, request: Request) -> JSONResponse:
        client = request.app.state.redis
        record = storage.get_request(client, request_id)
        # Чужой или несуществующий запрос -> одна и та же 404 (не раскрываем существование).
        owner = record.get("owner", "") if record else ""
        header_owner = request.headers.get("X-User-Id", "")
        if record is None or (owner and header_owner != owner):
            return _error(404, "REQUEST_NOT_FOUND", "Request not found")

        status = record.get("status", "pending")
        body: dict = {"request_id": request_id, "status": status}
        if status == "blocked":
            body["reason_code"] = record.get("reason_code", "DLP_POLICY")
        elif status == "failed":
            body["error"] = record.get("error", {"code": "INTERNAL_ERROR", "message": "Unknown failure"})
        elif status == "done":
            # Появится после реализации этапа модели (задача 9, Ходаков).
            body.update(
                {
                    "answer": record.get("answer"),
                    "model_id": record.get("model_id"),
                    "usage": record.get("usage"),
                }
            )
        return JSONResponse(status_code=200, content=body)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz", openapi_extra={"responses": {"200": {"description": "Redis доступен"}, "503": {"description": "redis_unavailable"}}})
    def readyz(request: Request) -> JSONResponse:
        try:
            request.app.state.redis.ping()
        except Exception:
            return JSONResponse(status_code=503, content={"status": "redis_unavailable"})
        return JSONResponse(status_code=200, content={"status": "ready"})

    return app
